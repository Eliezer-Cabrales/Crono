import json
import os
import sys
import time
import webbrowser
from datetime import datetime
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QTableWidget, QTableWidgetItem,
    QHeaderView, QGroupBox, QLineEdit, QDialog,
    QRadioButton, QComboBox, QMessageBox, QAbstractItemView,
    QApplication, QSpinBox, QProgressDialog
)
from PyQt6.QtCore import QTimer, Qt, QThread, pyqtSignal, QTime
from PyQt6.QtGui import QIcon

from scraper import get_meeting_data
from updater import check_for_updates, download_update, launch_windows_updater
from version import APP_VERSION, REPO_URL

FONT_FAMILY = "Helvetica, Arial, sans-serif"


class ScraperThread(QThread):
    data_fetched = pyqtSignal(list, bool, bool, bool)

    def __init__(self, is_manual=False):
        super().__init__()
        self.is_manual = is_manual

    def run(self):
        today = datetime.now().weekday()

        if today in (5, 6):
            data = [
                {"title": "Discurso Público", "duration_mins": 30},
                {"title": "Estudio de la Atalaya", "duration_mins": 60}
            ]
            self.data_fetched.emit(data, True, True, self.is_manual)
        else:
            data = get_meeting_data()
            success = bool(data)
            self.data_fetched.emit(data or [], False, success, self.is_manual)


class UpdateCheckThread(QThread):
    update_checked = pyqtSignal(object, bool)

    def __init__(self, is_manual=False):
        super().__init__()
        self.is_manual = is_manual

    def run(self):
        info = check_for_updates(APP_VERSION)
        self.update_checked.emit(info, self.is_manual)


class UpdateDownloadThread(QThread):
    progress = pyqtSignal(int, int)
    finished_ok = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, download_url: str, dest_path: str, expected_sha256: str | None = None):
        super().__init__()
        self.download_url = download_url
        self.dest_path = dest_path
        self.expected_sha256 = expected_sha256

    def run(self):
        try:
            path = download_update(
                self.download_url,
                self.dest_path,
                expected_sha256=self.expected_sha256,
                progress_callback=lambda done, total: self.progress.emit(done, total),
            )
            self.finished_ok.emit(path)
        except Exception as e:
            self.failed.emit(str(e))


class DisplayWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Pantalla de Proyección")
        self.setStyleSheet("background-color: black;")

        main_layout = QVBoxLayout()

        # Barra superior con la hora actual en la esquina superior derecha
        top_bar = QHBoxLayout()
        top_bar.addStretch()

        self.real_time_label = QLabel(QTime.currentTime().toString("hh:mm:ss"))
        self.real_time_label.setTextFormat(Qt.TextFormat.PlainText)
        self.real_time_label.setStyleSheet(
            f"font-size: 65px; font-weight: bold; color: white; font-family: {FONT_FAMILY}; padding: 10px 30px 0px 0px;"
        )
        top_bar.addWidget(self.real_time_label)

        main_layout.addLayout(top_bar)

        # Layout central para el cronómetro y los mensajes
        center_layout = QVBoxLayout()
        center_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.clock_label = QLabel("00:00")
        self.clock_label.setTextFormat(Qt.TextFormat.PlainText)
        self.clock_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.clock_label.setStyleSheet(
            f"font-size: 250px; font-weight: bold; color: white; font-family: {FONT_FAMILY};"
        )

        self.msg_label = QLabel("")
        self.msg_label.setTextFormat(Qt.TextFormat.PlainText)
        self.msg_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.msg_label.setStyleSheet("font-size: 60px; font-weight: bold; color: yellow;")

        center_layout.addWidget(self.clock_label)
        center_layout.addWidget(self.msg_label)

        main_layout.addLayout(center_layout)
        main_layout.setStretch(1, 1)
        self.setLayout(main_layout)

        # Temporizador para actualizar la hora actual cada segundo
        self.real_time_timer = QTimer(self)
        self.real_time_timer.timeout.connect(self.update_real_time)
        self.real_time_timer.start(1000)

    def update_real_time(self):
        self.real_time_label.setText(QTime.currentTime().toString("hh:mm:ss"))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)


class AddEditDialog(QDialog):
    def __init__(self, parent=None, title="", duration=5):
        super().__init__(parent)
        self.setWindowTitle("Asignación")
        self.setFixedSize(320, 165)

        layout = QVBoxLayout()

        layout.addWidget(QLabel("Título de la asignación:"))
        self.title_input = QLineEdit(title)
        self.title_input.setMaxLength(150)
        layout.addWidget(self.title_input)

        layout.addWidget(QLabel("Duración (minutos):"))
        self.duration_input = QSpinBox()
        self.duration_input.setRange(1, 600)
        self.duration_input.setSuffix(" min")
        try:
            initial_dur = max(1, min(600, int(float(duration))))
        except (ValueError, TypeError, OverflowError):
            initial_dur = 5
        self.duration_input.setValue(initial_dur)
        layout.addWidget(self.duration_input)

        btn = QPushButton("Guardar")
        btn.clicked.connect(self.accept)
        layout.addWidget(btn)

        self.setLayout(layout)

    def get_data(self):
        return self.title_input.text().strip(), self.duration_input.value()


class EditTimeDialog(QDialog):
    """Permite establecer los minutos y segundos ya transcurridos de una asignación."""

    def __init__(self, parent=None, assignment_title="", current_seconds=0.0, is_running=False):
        super().__init__(parent)
        self.setWindowTitle("Ajustar tiempo transcurrido")
        self.setMinimumWidth(360)
        self.start_immediately = False

        total_secs = max(0, int(current_seconds))
        init_mins = min(999, total_secs // 60)
        init_secs = total_secs % 60

        layout = QVBoxLayout()

        title_lbl = QLabel(assignment_title or "Asignación seleccionada")
        title_lbl.setTextFormat(Qt.TextFormat.PlainText)
        title_lbl.setStyleSheet("font-weight: bold; font-size: 13px;")
        title_lbl.setWordWrap(True)
        layout.addWidget(title_lbl)

        hint_lbl = QLabel("Indica cuánto tiempo ha pasado ya. El cronómetro seguirá contando desde ahí:")
        hint_lbl.setWordWrap(True)
        hint_lbl.setStyleSheet("font-size: 11px; color: #555555;")
        layout.addWidget(hint_lbl)

        time_row = QHBoxLayout()
        time_row.addWidget(QLabel("Minutos:"))
        self.min_spin = QSpinBox()
        self.min_spin.setRange(0, 999)
        self.min_spin.setValue(init_mins)
        time_row.addWidget(self.min_spin)

        time_row.addSpacing(12)
        time_row.addWidget(QLabel("Segundos:"))
        self.sec_spin = QSpinBox()
        self.sec_spin.setRange(0, 59)
        self.sec_spin.setValue(init_secs)
        time_row.addWidget(self.sec_spin)
        layout.addLayout(time_row)

        quick_row = QHBoxLayout()
        for add_mins in (1, 2, 3, 5):
            btn_quick = QPushButton(f"+{add_mins} min")
            btn_quick.clicked.connect(lambda _checked=False, m=add_mins: self._add_minutes(m))
            quick_row.addWidget(btn_quick)
        btn_zero = QPushButton("00:00")
        btn_zero.clicked.connect(self._reset_zero)
        quick_row.addWidget(btn_zero)
        layout.addLayout(quick_row)

        layout.addSpacing(8)
        actions_row = QHBoxLayout()

        btn_save = QPushButton("Guardar")
        btn_save.clicked.connect(self._save_only)
        actions_row.addWidget(btn_save)

        if not is_running:
            btn_save_start = QPushButton("Guardar e Iniciar")
            btn_save_start.setDefault(True)
            btn_save_start.clicked.connect(self._save_and_start)
            actions_row.addWidget(btn_save_start)
        else:
            btn_save.setDefault(True)

        btn_cancel = QPushButton("Cancelar")
        btn_cancel.clicked.connect(self.reject)
        actions_row.addWidget(btn_cancel)

        layout.addLayout(actions_row)
        self.setLayout(layout)

    def _add_minutes(self, mins: int):
        self.min_spin.setValue(min(999, self.min_spin.value() + mins))

    def _reset_zero(self):
        self.min_spin.setValue(0)
        self.sec_spin.setValue(0)

    def _save_only(self):
        self.start_immediately = False
        self.accept()

    def _save_and_start(self):
        self.start_immediately = True
        self.accept()

    def get_result(self) -> tuple[float, bool]:
        seconds = float(self.min_spin.value() * 60 + self.sec_spin.value())
        return seconds, self.start_immediately


class SettingsDialog(QDialog):
    def __init__(self, parent, current_mode, current_target_idx):
        super().__init__(parent)
        self.setWindowTitle("Ajustes de Configuración")
        self.setFixedSize(420, 300)

        self.mode = current_mode
        self.target_idx = current_target_idx

        layout = QVBoxLayout()

        layout.addWidget(QLabel("<b>Modo del Cronómetro:</b>"))
        self.radio_reg = QRadioButton("Cuenta Regresiva (A cero)")
        self.radio_prog = QRadioButton("Cuenta Progresiva (Hacia arriba)")

        if current_mode == "Regresiva":
            self.radio_reg.setChecked(True)
        else:
            self.radio_prog.setChecked(True)

        layout.addWidget(self.radio_reg)
        layout.addWidget(self.radio_prog)

        layout.addSpacing(15)
        layout.addWidget(QLabel("<b>Escritorio / Pantalla de Proyección:</b>"))

        self.combo = QComboBox()
        screens = QApplication.screens()
        for i, screen in enumerate(screens):
            geom = screen.geometry()
            self.combo.addItem(f"Pantalla {i+1} ({geom.width()}x{geom.height()}) - {screen.name()}")

        if 0 <= current_target_idx < len(screens):
            self.combo.setCurrentIndex(current_target_idx)
        elif screens:
            self.combo.setCurrentIndex(len(screens) - 1)

        layout.addWidget(self.combo)

        layout.addSpacing(15)
        version_row = QHBoxLayout()
        version_lbl = QLabel(f"Versión instalada: v{APP_VERSION}")
        version_lbl.setTextFormat(Qt.TextFormat.PlainText)
        version_row.addWidget(version_lbl)
        version_row.addStretch()

        if parent is not None and hasattr(parent, "check_updates"):
            btn_check_update = QPushButton("Buscar actualizaciones")
            btn_check_update.clicked.connect(lambda: parent.check_updates(is_manual=True))
            version_row.addWidget(btn_check_update)
        layout.addLayout(version_row)

        layout.addStretch()
        btn = QPushButton("Guardar y Cerrar")
        btn.clicked.connect(self.save_and_close)
        layout.addWidget(btn)

        self.setLayout(layout)

    def save_and_close(self):
        self.mode = "Regresiva" if self.radio_reg.isChecked() else "Progresiva"
        self.target_idx = self.combo.currentIndex()
        self.accept()


class StopwatchApp(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Rahab v{APP_VERSION}")
        self.setWindowIcon(QIcon("rahab_icon.ico"))
        self.resize(780, 600)

        self.config_file = self._resolve_config_path()

        self.timer_mode = "Progresiva"
        self.target_monitor_idx = -1

        self.is_running = False
        self.is_msg_visible = False
        self.active_row_index = -1
        self.time_elapsed = 0.0
        self.time_left = 0.0
        self.total_duration = 0.0
        self.last_update_time = 0.0

        self.display_window = None
        self.timer = QTimer()
        self.timer.timeout.connect(self.run_clock_engine)

        self.load_config()

        self.assignments = []
        self.scraper_thread = None
        self.update_check_thread = None
        self.update_download_thread = None
        self.update_progress_dialog = None

        self.init_ui()
        self.refresh_table()

        self.start_fetch_assignments(is_manual=False)
        self.check_updates(is_manual=False)

        if len(QApplication.screens()) > 1:
            QTimer.singleShot(500, self.open_second_screen)

    def _resolve_config_path(self) -> str:
        appdata = os.environ.get("APPDATA")
        if appdata:
            return os.path.join(appdata, "Rahab", "rahab_config.json")
        return "rahab_config.json"

    def start_fetch_assignments(self, is_manual=False):
        if self.scraper_thread and self.scraper_thread.isRunning():
            return

        self.btn_refresh.setEnabled(False)
        self.btn_refresh.setText("⏳ Actualizando...")
        self.sync_status_label.setText("Conectando con jw.org...")
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #666666;")

        self.scraper_thread = ScraperThread(is_manual=is_manual)
        self.scraper_thread.data_fetched.connect(self.on_data_fetched)
        self.scraper_thread.start()

    def refresh_assignments(self):
        if self.is_running:
            QMessageBox.warning(
                self,
                "Cronómetro en marcha",
                "Detén el cronómetro antes de actualizar las asignaciones."
            )
            return

        if any(a.get("actual_seconds", 0.0) > 0 for a in self.assignments):
            reply = QMessageBox.question(
                self,
                "Actualizar asignaciones",
                "Ya hay tiempos registrados en la tabla. Si vuelves a descargar las asignaciones, se reemplazarán las actuales.\n\n¿Deseas continuar?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        self.start_fetch_assignments(is_manual=True)

    def on_data_fetched(self, raw_data, is_weekend, success, is_manual):
        self.btn_refresh.setEnabled(True)
        self.btn_refresh.setText("↻ Actualizar")

        if is_manual and not success:
            self.sync_status_label.setText("No se pudo conectar con jw.org. Se mantienen las asignaciones actuales.")
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #D9534F;")
            QMessageBox.warning(
                self,
                "Error de conexión",
                "No se pudieron descargar las asignaciones desde jw.org.\n\nComprueba tu conexión a internet y vuelve a intentarlo."
            )
            return

        items = list(raw_data)
        if not is_weekend:
            if not success:
                items = [
                    {"title": "Tesoros de la Biblia", "duration_mins": 10},
                    {"title": "Perlas escondidas", "duration_mins": 10},
                    {"title": "Lectura de la Biblia", "duration_mins": 4}
                ]

            items.insert(0, {"title": "Palabras de introducción", "duration_mins": 1})
            items.append({"title": "Palabras de conclusión", "duration_mins": 3})

        self.assignments = [
            {
                "title": str(item["title"]),
                "duration_mins": max(1, min(600, int(float(item.get("duration_mins", 1))))),
                "actual_seconds": 0.0
            }
            for item in items
        ]

        self.refresh_table()
        if self.assignments:
            self.table.selectRow(0)
            self.on_assignment_selected()

        if is_weekend:
            self.sync_status_label.setText("Reunión de fin de semana cargada.")
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #2E7D32;")
        elif success:
            now_str = datetime.now().strftime("%H:%M:%S")
            self.sync_status_label.setText(f"Sincronizado con jw.org ({now_str}).")
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #2E7D32;")
        else:
            self.sync_status_label.setText("Sin conexión con jw.org (usando valores por defecto). Pulsa Actualizar para reintentar.")
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #D97706;")

    def check_updates(self, is_manual=False):
        if self.update_check_thread and self.update_check_thread.isRunning():
            return

        self.update_check_thread = UpdateCheckThread(is_manual=is_manual)
        self.update_check_thread.update_checked.connect(self.on_update_checked)
        self.update_check_thread.start()

    def on_update_checked(self, update_info, is_manual):
        if not update_info:
            if is_manual:
                QMessageBox.information(
                    self,
                    "Actualizaciones",
                    f"Ya tienes instalada la última versión disponible (v{APP_VERSION})."
                )
            return

        new_ver = update_info.get("version", "")
        notes = update_info.get("notes", "")
        notes_block = f"\n\nNovedades:\n{notes}" if notes else ""

        reply = QMessageBox.question(
            self,
            "Nueva versión disponible",
            f"Hay una nueva versión de Rahab disponible en el repositorio.\n\n"
            f"Versión actual: v{APP_VERSION}\n"
            f"Nueva versión: v{new_ver}{notes_block}\n\n"
            f"¿Deseas actualizar ahora?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        if not getattr(sys, "frozen", False):
            open_repo = QMessageBox.question(
                self,
                "Ejecución desde código fuente",
                "Estás ejecutando Rahab desde Python (código fuente).\n"
                "Actualiza el repositorio con 'git pull' o descarga el nuevo ejecutable desde GitHub.\n\n"
                "¿Quieres abrir el repositorio en el navegador?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if open_repo == QMessageBox.StandardButton.Yes:
                webbrowser.open_new(update_info.get("html_url") or REPO_URL)
            return

        self.start_update_download(update_info)

    def start_update_download(self, update_info: dict):
        if self.update_download_thread and self.update_download_thread.isRunning():
            return

        current_exe = os.path.abspath(sys.executable)
        new_exe_path = current_exe + ".new"

        self.update_progress_dialog = QProgressDialog(
            f"Descargando Rahab v{update_info['version']}...",
            None,
            0,
            100,
            self
        )
        self.update_progress_dialog.setWindowTitle("Actualizando Rahab")
        self.update_progress_dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.update_progress_dialog.setMinimumDuration(0)
        self.update_progress_dialog.setValue(0)
        self.update_progress_dialog.show()

        self.update_download_thread = UpdateDownloadThread(
            download_url=update_info["download_url"],
            dest_path=new_exe_path,
            expected_sha256=update_info.get("sha256"),
        )
        self.update_download_thread.progress.connect(self._on_update_download_progress)
        self.update_download_thread.finished_ok.connect(
            lambda path: self._on_update_download_finished(path, current_exe)
        )
        self.update_download_thread.failed.connect(self._on_update_download_failed)
        self.update_download_thread.start()

    def _on_update_download_progress(self, downloaded: int, total: int):
        if not self.update_progress_dialog:
            return
        if total > 0:
            pct = min(100, int((downloaded * 100) / total))
            self.update_progress_dialog.setMaximum(100)
            self.update_progress_dialog.setValue(pct)
        else:
            self.update_progress_dialog.setMaximum(0)

    def _on_update_download_finished(self, new_exe_path: str, current_exe: str):
        if self.update_progress_dialog:
            self.update_progress_dialog.close()
            self.update_progress_dialog = None

        try:
            launch_windows_updater(new_exe_path, current_exe, os.getpid())
        except Exception as e:
            QMessageBox.critical(
                self,
                "Error al aplicar actualización",
                f"La descarga terminó, pero no se pudo iniciar el actualizador:\n{e}"
            )
            return

        QApplication.quit()

    def _on_update_download_failed(self, error_msg: str):
        if self.update_progress_dialog:
            self.update_progress_dialog.close()
            self.update_progress_dialog = None

        QMessageBox.warning(
            self,
            "Error al actualizar",
            f"No se pudo completar la descarga de la actualización:\n{error_msg}"
        )

    def closeEvent(self, event):
        for thread in (self.scraper_thread, self.update_check_thread, self.update_download_thread):
            if thread and thread.isRunning():
                thread.quit()
                thread.wait(1000)
        if self.display_window and self.display_window.isVisible():
            self.display_window.close()
        event.accept()

    def load_config(self):
        candidate_paths = [self.config_file]
        if self.config_file != "rahab_config.json":
            candidate_paths.append("rahab_config.json")

        for path in candidate_paths:
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        mode = data.get("timer_mode", "Progresiva")
                        if mode in ("Regresiva", "Progresiva"):
                            self.timer_mode = mode
                        idx = data.get("target_monitor_idx", -1)
                        if isinstance(idx, int) and not isinstance(idx, bool):
                            self.target_monitor_idx = idx
                    break
                except Exception:
                    pass

        screens = QApplication.screens()
        if screens and (self.target_monitor_idx < 0 or self.target_monitor_idx >= len(screens)):
            self.target_monitor_idx = len(screens) - 1

    def save_config(self):
        data = {
            "timer_mode": self.timer_mode,
            "target_monitor_idx": self.target_monitor_idx
        }
        try:
            parent_dir = os.path.dirname(self.config_file)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(self.config_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    def init_ui(self):
        main_layout = QVBoxLayout()

        top_bar = QHBoxLayout()

        title_layout = QVBoxLayout()
        title_layout.setSpacing(0)

        title = QLabel(f"<b>Rahab</b> <span style='font-size: 11px; color: #666666;'>v{APP_VERSION}</span>")
        title.setStyleSheet("font-size: 16px;")

        subtitle = QLabel("(Esta aplicación está creada exclusivamente para el Salón del Reino de los Testigos de Jehová de Chiclana de la Frontera)")
        subtitle.setStyleSheet("font-size: 8px;")

        title_layout.addWidget(title)
        title_layout.addWidget(subtitle)

        btn_help = QPushButton("ℹ Ayuda")
        btn_help.clicked.connect(self.open_help)

        btn_settings = QPushButton("⚙ Ajustes")
        btn_settings.clicked.connect(self.open_settings)

        top_bar.addLayout(title_layout)
        top_bar.addStretch()
        top_bar.addWidget(btn_help)
        top_bar.addWidget(btn_settings)

        main_layout.addLayout(top_bar)

        content_layout = QHBoxLayout()

        left_panel = QVBoxLayout()
        assignments_header = QHBoxLayout()
        assignments_header.addWidget(QLabel("<b>Asignaciones de la Reunión:</b>"))
        assignments_header.addStretch()

        self.btn_refresh = QPushButton("↻ Actualizar")
        self.btn_refresh.setToolTip("Volver a descargar las asignaciones de la semana desde jw.org")
        self.btn_refresh.clicked.connect(self.refresh_assignments)
        assignments_header.addWidget(self.btn_refresh)
        left_panel.addLayout(assignments_header)

        self.sync_status_label = QLabel("")
        self.sync_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #666666;")
        left_panel.addWidget(self.sync_status_label)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Asignación", "Previsto", "Real"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self.on_assignment_selected)
        self.table.cellDoubleClicked.connect(self.on_table_double_clicked)
        left_panel.addWidget(self.table)

        btn_row1 = QHBoxLayout()
        btn_add = QPushButton("+ Añadir")
        btn_edit = QPushButton("✏ Editar")
        btn_del = QPushButton("- Eliminar")
        btn_add.clicked.connect(self.add_slot)
        btn_edit.clicked.connect(self.edit_slot)
        btn_del.clicked.connect(self.delete_slot)
        btn_row1.addWidget(btn_add)
        btn_row1.addWidget(btn_edit)
        btn_row1.addWidget(btn_del)
        left_panel.addLayout(btn_row1)

        btn_row2 = QHBoxLayout()
        btn_up = QPushButton("↑ Subir")
        btn_down = QPushButton("↓ Bajar")
        btn_up.clicked.connect(self.move_up)
        btn_down.clicked.connect(self.move_down)
        btn_row2.addWidget(btn_up)
        btn_row2.addWidget(btn_down)
        left_panel.addLayout(btn_row2)

        content_layout.addLayout(left_panel, stretch=6)

        right_panel = QVBoxLayout()
        right_panel.addWidget(QLabel("<b>Tiempo:</b>"))

        self.local_clock = QLabel("00:00")
        self.local_clock.setTextFormat(Qt.TextFormat.PlainText)
        self.local_clock.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.local_clock.setStyleSheet(f"font-size: 48px; font-weight: bold; color: #3399FF; font-family: {FONT_FAMILY};")
        right_panel.addWidget(self.local_clock)

        self.btn_toggle = QPushButton("Iniciar")
        self.btn_toggle.setMinimumHeight(40)
        self.btn_toggle.clicked.connect(self.toggle)

        self.btn_edit_time = QPushButton("⏱ Ajustar tiempo")
        self.btn_edit_time.setMinimumHeight(36)
        self.btn_edit_time.setToolTip("Establecer minutos y segundos ya transcurridos para empezar o continuar desde ahí")
        self.btn_edit_time.clicked.connect(self.edit_elapsed_time)

        btn_reset = QPushButton("🔄 Reiniciar")
        btn_reset.setMinimumHeight(36)
        btn_reset.clicked.connect(self.hard_reset_timer)

        btn_screen = QPushButton("Abrir Segunda Pantalla")
        btn_screen.setMinimumHeight(40)
        btn_screen.clicked.connect(self.open_second_screen)

        right_panel.addWidget(self.btn_toggle)
        right_panel.addWidget(self.btn_edit_time)
        right_panel.addWidget(btn_reset)
        right_panel.addSpacing(12)
        right_panel.addWidget(btn_screen)

        msg_group = QGroupBox("Mensaje para el discursante")
        msg_layout = QVBoxLayout()
        self.msg_input = QLineEdit()
        self.msg_input.setMaxLength(200)
        msg_layout.addWidget(self.msg_input)

        self.btn_msg_toggle = QPushButton("Mostrar")
        self.btn_msg_toggle.clicked.connect(self.toggle_message)
        msg_layout.addWidget(self.btn_msg_toggle)

        msg_group.setLayout(msg_layout)

        right_panel.addWidget(msg_group)
        right_panel.addStretch()

        content_layout.addLayout(right_panel, stretch=4)
        main_layout.addLayout(content_layout)
        self.setLayout(main_layout)

    def _format_actual_time(self, secs: float) -> str:
        if secs <= 0:
            return "--:--"
        m, s = int(secs // 60), int(secs % 60)
        return f"{m:02d}:{s:02d}"

    def refresh_table(self):
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.assignments))
        for row, item in enumerate(self.assignments):
            self.table.setItem(row, 0, QTableWidgetItem(item["title"]))
            self.table.setItem(row, 1, QTableWidgetItem(f"{int(item['duration_mins'])} min"))

            item_actual = QTableWidgetItem(self._format_actual_time(item["actual_seconds"]))
            item_actual.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 2, item_actual)
        self.table.blockSignals(False)

    def sync_timer_from_row(self, row: int):
        if 0 <= row < len(self.assignments):
            selected_task = self.assignments[row]
            self.total_duration = float(selected_task["duration_mins"] * 60)
            elapsed = max(0.0, float(selected_task.get("actual_seconds", 0.0)))
            self.time_elapsed = elapsed
            self.time_left = self.total_duration - elapsed
            self.update_interfaces()

    def on_assignment_selected(self):
        if self.is_running:
            return

        row = self.table.currentRow()
        if row >= 0:
            self.sync_timer_from_row(row)

    def on_table_double_clicked(self, row: int, column: int):
        if row < 0 or row >= len(self.assignments):
            return
        if column == 2:
            self.edit_elapsed_time()
        elif not self.is_running:
            self.edit_slot()

    def edit_elapsed_time(self):
        row = self.active_row_index if self.is_running else self.table.currentRow()
        if row < 0 or row >= len(self.assignments):
            QMessageBox.information(self, "Sin selección", "Selecciona primero una asignación de la lista.")
            return

        task = self.assignments[row]
        dialog = EditTimeDialog(
            self,
            assignment_title=task["title"],
            current_seconds=task.get("actual_seconds", 0.0),
            is_running=self.is_running,
        )
        if dialog.exec():
            new_seconds, start_now = dialog.get_result()
            self.assignments[row]["actual_seconds"] = new_seconds
            self.total_duration = float(task["duration_mins"] * 60)
            self.time_elapsed = new_seconds
            self.time_left = self.total_duration - new_seconds

            if self.is_running:
                self.last_update_time = time.time()

            item = self.table.item(row, 2)
            if item:
                item.setText(self._format_actual_time(new_seconds))

            self.update_interfaces()

            if start_now and not self.is_running:
                self.table.selectRow(row)
                self.toggle()

    def add_slot(self):
        dialog = AddEditDialog(self)
        if dialog.exec():
            title, dur = dialog.get_data()
            if title and dur:
                self.assignments.append({"title": title, "duration_mins": int(dur), "actual_seconds": 0.0})
                self.refresh_table()
                self.table.selectRow(len(self.assignments) - 1)

    def edit_slot(self):
        row = self.table.currentRow()
        if row >= 0:
            task = self.assignments[row]
            dialog = AddEditDialog(self, task["title"], int(task["duration_mins"]))
            if dialog.exec():
                title, dur = dialog.get_data()
                if title and dur:
                    self.assignments[row]["title"] = title
                    self.assignments[row]["duration_mins"] = int(dur)
                    self.refresh_table()
                    self.table.selectRow(row)
                    self.on_assignment_selected()

    def delete_slot(self):
        if self.is_running:
            QMessageBox.warning(self, "Cronómetro en marcha", "Detén el cronómetro antes de eliminar una asignación.")
            return
        row = self.table.currentRow()
        if row >= 0:
            del self.assignments[row]
            self.refresh_table()
            if self.assignments:
                next_idx = min(row, len(self.assignments) - 1)
                self.table.selectRow(next_idx)
                self.on_assignment_selected()
            else:
                self.total_duration = 0.0
                self.reset_timer_state()

    def move_up(self):
        if self.is_running:
            return
        row = self.table.currentRow()
        if row > 0:
            self.assignments[row], self.assignments[row - 1] = self.assignments[row - 1], self.assignments[row]
            self.refresh_table()
            self.table.selectRow(row - 1)

    def move_down(self):
        if self.is_running:
            return
        row = self.table.currentRow()
        if 0 <= row < len(self.assignments) - 1:
            self.assignments[row], self.assignments[row + 1] = self.assignments[row + 1], self.assignments[row]
            self.refresh_table()
            self.table.selectRow(row + 1)

    def toggle_message(self):
        if self.is_msg_visible:
            self.hide_message()
        else:
            self.show_message()

    def show_message(self):
        if self.display_window and self.display_window.isVisible():
            self.display_window.msg_label.setText(self.msg_input.text().strip())
        self.is_msg_visible = True
        self.btn_msg_toggle.setText("Ocultar")

    def hide_message(self):
        self.msg_input.setText("")
        if self.display_window and self.display_window.isVisible():
            self.display_window.msg_label.setText("")
        self.is_msg_visible = False
        self.btn_msg_toggle.setText("Mostrar")

    def open_help(self):
        webbrowser.open_new(REPO_URL)

    def open_settings(self):
        dialog = SettingsDialog(self, self.timer_mode, self.target_monitor_idx)
        if dialog.exec():
            self.timer_mode = dialog.mode
            self.target_monitor_idx = dialog.target_idx
            self.save_config()
            if not self.is_running:
                row = self.table.currentRow()
                if row >= 0:
                    self.sync_timer_from_row(row)
                else:
                    self.reset_timer_state()
            else:
                self.update_interfaces()

            if self.display_window and self.display_window.isVisible():
                self.display_window.close()
            self.open_second_screen()

    def open_second_screen(self):
        if self.display_window and self.display_window.isVisible():
            return

        screens = QApplication.screens()
        if not screens:
            return

        if 0 <= self.target_monitor_idx < len(screens):
            target_screen = screens[self.target_monitor_idx]
        else:
            target_screen = screens[-1]

        self.display_window = DisplayWindow()

        self.display_window.setScreen(target_screen)
        self.display_window.move(target_screen.geometry().topLeft())
        self.display_window.showFullScreen()

        self.update_interfaces()

    def hard_reset_timer(self):
        row = self.active_row_index if self.is_running else self.table.currentRow()
        if 0 <= row < len(self.assignments):
            self.assignments[row]["actual_seconds"] = 0.0
            self.refresh_table()
            self.table.selectRow(row)
        self.reset_timer_state()

    def reset_timer_state(self):
        self.is_running = False
        self.timer.stop()
        if hasattr(self, "btn_toggle"):
            self.btn_toggle.setText("Iniciar")
        if self.timer_mode == "Regresiva":
            self.time_left = self.total_duration
        else:
            self.time_elapsed = 0.0
        self.update_interfaces()

    def toggle(self):
        if self.is_running:
            self.is_running = False
            self.timer.stop()
            self.btn_toggle.setText("Iniciar")

            next_row = self.active_row_index + 1
            if 0 <= next_row < self.table.rowCount():
                self.table.selectRow(next_row)

        else:
            row = self.table.currentRow()
            if row >= 0:
                self.active_row_index = row
                selected_task = self.assignments[self.active_row_index]
                self.total_duration = float(selected_task["duration_mins"] * 60)

                existing_elapsed = max(0.0, float(selected_task.get("actual_seconds", 0.0)))
                self.time_elapsed = existing_elapsed
                self.time_left = self.total_duration - existing_elapsed

                item = self.table.item(self.active_row_index, 2)
                if item:
                    item.setText(self._format_actual_time(existing_elapsed))

                self.is_running = True
                self.btn_toggle.setText("Parar")
                self.last_update_time = time.time()
                self.update_interfaces()
                self.timer.start(100)

    def run_clock_engine(self):
        if not self.is_running or self.active_row_index < 0 or self.active_row_index >= len(self.assignments):
            return

        current_time = time.time()
        elapsed = current_time - self.last_update_time
        self.last_update_time = current_time

        if self.timer_mode == "Regresiva":
            self.time_left -= elapsed
            self.time_elapsed += elapsed
        else:
            self.time_elapsed += elapsed
            self.time_left = self.total_duration - self.time_elapsed

        self.assignments[self.active_row_index]["actual_seconds"] += elapsed
        secs = self.assignments[self.active_row_index]["actual_seconds"]
        m, s = int(secs // 60), int(secs % 60)

        item = self.table.item(self.active_row_index, 2)
        if item:
            item.setText(f"{m:02d}:{s:02d}")

        self.update_interfaces()

    def update_interfaces(self):
        if self.timer_mode == "Regresiva":
            active_seconds = self.time_left
            remaining_time = self.time_left
        else:
            active_seconds = self.time_elapsed
            remaining_time = self.total_duration - self.time_elapsed

        display_seconds = abs(active_seconds)

        minutes = int(display_seconds // 60)
        seconds = int(display_seconds % 60)

        sign = "-" if active_seconds < 0 and self.timer_mode == "Regresiva" else ""
        time_string = f"{sign}{minutes:02d}:{seconds:02d}"

        if remaining_time <= 0 and self.total_duration > 0:
            local_color = "red"
            display_color = "red"
        elif remaining_time <= 60 and self.total_duration > 0:
            local_color = "orange"
            display_color = "yellow"
        else:
            local_color = "#3399FF"
            display_color = "white"

        self.local_clock.setText(time_string)
        self.local_clock.setStyleSheet(
            f"font-size: 48px; font-weight: bold; color: {local_color}; font-family: {FONT_FAMILY};"
        )

        if self.display_window and self.display_window.isVisible():
            self.display_window.clock_label.setText(time_string)
            self.display_window.clock_label.setStyleSheet(
                f"font-size: 280px; font-weight: bold; color: {display_color}; font-family: {FONT_FAMILY};"
            )
