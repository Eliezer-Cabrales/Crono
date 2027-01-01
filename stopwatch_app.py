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
    QApplication, QSpinBox, QProgressDialog, QCheckBox
)
from PyQt6.QtCore import QTimer, Qt, QThread, pyqtSignal, QTime
from PyQt6.QtGui import QIcon, QColor, QBrush, QFont

from baruc_client import (
    BarucError,
    DPAPI_PROGRAM_ENTROPY,
    DPAPI_TIMINGS_ENTROPY,
    build_assignments_from_baruc,
    build_assignments_from_baruc_program,
    build_timing_report_payload,
    clean_token,
    enrich_assignments_with_baruc,
    fetch_baruc_program,
    fetch_baruc_schedule,
    normalize_baruc_domain,
    protect_token,
    send_baruc_timing_report,
    unprotect_token,
)
from updater import check_for_updates_with_status, download_update, launch_windows_updater
from version import APP_VERSION, REPO_URL

FONT_FAMILY = "Helvetica, Arial, sans-serif"


def _resource_path(filename: str) -> str:
    """Resuelve recursos empaquetados tanto desde código fuente como desde PyInstaller."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    candidate = os.path.join(base, filename)
    if os.path.exists(candidate):
        return candidate
    return filename


_DETACHED_THREADS: set[QThread] = set()


def _detach_running_thread(thread: QThread | None, wait_ms: int = 1200) -> None:
    """Desconecta señales y evita que Qt aborte destruyendo un QThread bloqueado en red."""
    if not thread or not thread.isRunning():
        return
    for sig_name in ("finished_ok", "failed", "data_fetched", "progress"):
        sig = getattr(thread, sig_name, None)
        if sig is not None:
            try:
                sig.disconnect()
            except Exception:
                pass
    thread.quit()
    if not thread.wait(wait_ms) and thread.isRunning():
        _DETACHED_THREADS.add(thread)
        try:
            thread.finished.connect(lambda t=thread: _DETACHED_THREADS.discard(t))
        except Exception:
            pass


class ScraperThread(QThread):
    # (program_items, is_weekend, program_success, is_manual, baruc_data_or_none, error_msg, program_meta)
    data_fetched = pyqtSignal(list, bool, bool, bool, object, str, object)

    def __init__(
        self,
        is_manual: bool = False,
        baruc_program_enabled: bool = False,
        baruc_program_token_dpapi: str = "",
        baruc_enabled: bool = False,
        baruc_domain: str = "",
        baruc_token_dpapi: str = "",
    ):
        super().__init__()
        self.is_manual = is_manual
        self.baruc_program_enabled = baruc_program_enabled
        self.baruc_program_token_dpapi = baruc_program_token_dpapi
        self.baruc_enabled = baruc_enabled
        self.baruc_domain = baruc_domain
        self.baruc_token_dpapi = baruc_token_dpapi

    def run(self):
        today = datetime.now().weekday()

        if today in (5, 6):
            data = [
                {"title": "Discurso Público", "duration_mins": 30},
                {"title": "Estudio de la Atalaya", "duration_mins": 60}
            ]
            self.data_fetched.emit(data, True, True, self.is_manual, None, "", None)
            return

        program_items: list[dict] = []
        program_meta = None
        program_error = ""

        # 1. API dedicada de Programa Semanal de Baruc (/api/v1/rahab/program — solo títulos y tiempos)
        if self.baruc_program_enabled:
            if not self.baruc_domain:
                program_error = "Falta configurar el dominio de Baruc en Ajustes."
            else:
                prog_token = unprotect_token(self.baruc_program_token_dpapi, entropy=DPAPI_PROGRAM_ENTROPY)
                if not prog_token:
                    program_error = "No se pudo leer el token de programa de Baruc. Vuelve a guardarlo en Ajustes."
                else:
                    try:
                        program_meta = fetch_baruc_program(self.baruc_domain, prog_token)
                        program_items = build_assignments_from_baruc_program(program_meta)
                    except BarucError as e:
                        program_error = str(e)
                    except Exception:
                        program_error = "Error inesperado al descargar el programa desde Baruc."

        # 2. API opcional de Participantes y Zoom de Baruc (/api/v1/rahab)
        baruc_data = None
        baruc_error = ""
        if self.baruc_enabled:
            if not self.baruc_domain:
                baruc_error = "Falta configurar el dominio de Baruc en Ajustes."
            else:
                token = unprotect_token(self.baruc_token_dpapi)
                if not token:
                    baruc_error = "No se pudo leer el token de participantes de Baruc. Vuelve a guardarlo en Ajustes."
                else:
                    try:
                        baruc_data = fetch_baruc_schedule(self.baruc_domain, token)
                    except BarucError as e:
                        baruc_error = str(e)
                    except Exception:
                        baruc_error = "Error inesperado al consultar participantes en Baruc."

        program_success = bool(program_items) or (isinstance(program_meta, dict) and bool(program_meta.get("special_override")))
        combined_err = " · ".join(e for e in (program_error, baruc_error) if e)
        self.data_fetched.emit(program_items, False, program_success, self.is_manual, baruc_data, combined_err, program_meta)


class BarucFetchThread(QThread):
    """Consulta Baruc en segundo plano (para probar conexión de Programa o Participantes, o enriquecer la tabla)."""

    finished_ok = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(
        self,
        domain: str,
        plain_token: str | None = None,
        protected_token: str = "",
        mode: str = "schedule",  # "schedule" (/api/v1/rahab) | "program" (/api/v1/rahab/program)
    ):
        super().__init__()
        self.domain = domain
        self._plain_token = plain_token
        self._protected_token = protected_token
        self.mode = mode

    def run(self):
        try:
            ent = DPAPI_PROGRAM_ENTROPY if self.mode == "program" else None
            if self._plain_token:
                token = clean_token(self._plain_token)
            elif ent is not None:
                token = unprotect_token(self._protected_token, entropy=ent)
            else:
                token = unprotect_token(self._protected_token)
            if not token:
                self.failed.emit("No hay un token de Baruc configurado.")
                return
            data = (
                fetch_baruc_program(self.domain, token)
                if self.mode == "program"
                else fetch_baruc_schedule(self.domain, token)
            )
            self.finished_ok.emit(data)
        except BarucError as e:
            self.failed.emit(str(e))
        except Exception:
            self.failed.emit("No se pudo completar la conexión con Baruc.")
        finally:
            self._plain_token = None


class BarucReportThread(QThread):
    """Envía el informe de tiempos a Baruc en segundo plano sin bloquear el cronómetro."""

    finished_ok = pyqtSignal(dict, bool)
    failed = pyqtSignal(str, bool)

    def __init__(
        self,
        domain: str,
        protected_token: str,
        payload: dict,
        is_auto: bool = False,
    ):
        super().__init__()
        self.domain = domain
        self._protected_token = protected_token
        self.payload = payload
        self.is_auto = is_auto

    def run(self):
        token = None
        try:
            token = unprotect_token(self._protected_token, entropy=DPAPI_TIMINGS_ENTROPY)
            if not token:
                self.failed.emit(
                    "No se pudo leer el token de informes de Baruc. Vuelve a guardarlo en Ajustes.",
                    self.is_auto,
                )
                return
            res = send_baruc_timing_report(self.domain, token, self.payload)
            self.finished_ok.emit(res, self.is_auto)
        except BarucError as e:
            self.failed.emit(str(e), self.is_auto)
        except Exception:
            self.failed.emit("No se pudo enviar el informe de tiempos a Baruc.", self.is_auto)
        finally:
            token = None


class UpdateCheckThread(QThread):
    # (update_info_or_none, is_manual, reached_server)
    update_checked = pyqtSignal(object, bool, bool)

    def __init__(self, is_manual=False):
        super().__init__()
        self.is_manual = is_manual

    def run(self):
        info, reached = check_for_updates_with_status(APP_VERSION)
        self.update_checked.emit(info, self.is_manual, reached)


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

    def closeEvent(self, event):
        self.real_time_timer.stop()
        super().closeEvent(event)


class AddEditDialog(QDialog):
    def __init__(
        self,
        parent=None,
        title="",
        duration=5,
        baruc_enabled=False,
        assignee="",
        modality="",
    ):
        super().__init__(parent)
        self.setWindowTitle("Asignación")
        self.baruc_enabled = baruc_enabled
        self.setMinimumWidth(340)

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

        self.assignee_input = None
        self.modality_combo = None
        if self.baruc_enabled:
            layout.addWidget(QLabel("Participante(s):"))
            self.assignee_input = QLineEdit(assignee)
            self.assignee_input.setMaxLength(150)
            self.assignee_input.setPlaceholderText("Opcional (ej. Nombre / Ayudante)")
            layout.addWidget(self.assignee_input)

            layout.addWidget(QLabel("Modalidad:"))
            self.modality_combo = QComboBox()
            self.modality_combo.addItem("Sin especificar", "")
            self.modality_combo.addItem("Presencial", "presencial")
            self.modality_combo.addItem("Zoom", "zoom")
            norm_mod = (modality or "").strip().lower()
            idx = self.modality_combo.findData(norm_mod)
            self.modality_combo.setCurrentIndex(idx if idx >= 0 else 0)
            layout.addWidget(self.modality_combo)

        btn = QPushButton("Guardar")
        btn.clicked.connect(self.accept)
        layout.addWidget(btn)

        self.setLayout(layout)

    def get_data(self):
        title = self.title_input.text().strip()
        duration = self.duration_input.value()
        if self.baruc_enabled and self.assignee_input is not None and self.modality_combo is not None:
            assignee = self.assignee_input.text().strip()
            modality = str(self.modality_combo.currentData() or "")
            return title, duration, assignee, modality
        return title, duration, None, None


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
    def __init__(
        self,
        parent,
        current_mode: str,
        current_target_idx: int,
        baruc_program_enabled: bool = False,
        baruc_program_token_dpapi: str = "",
        baruc_enabled: bool = False,
        baruc_domain: str = "",
        baruc_token_dpapi: str = "",
        baruc_timings_enabled: bool = False,
        baruc_timings_token_dpapi: str = "",
    ):
        super().__init__(parent)
        self.setWindowTitle("Ajustes de Configuración")
        self.setMinimumWidth(540)

        self.mode = current_mode
        self.target_idx = current_target_idx

        self.baruc_program_enabled = baruc_program_enabled
        self._existing_program_token_dpapi = baruc_program_token_dpapi
        self.has_existing_program_token = bool(baruc_program_token_dpapi)
        self._clear_program_token_requested = False
        self.program_token_changed = False
        self.new_program_token_dpapi = baruc_program_token_dpapi

        self.baruc_enabled = baruc_enabled
        self.baruc_domain = baruc_domain
        self._existing_token_dpapi = baruc_token_dpapi
        self.has_existing_token = bool(baruc_token_dpapi)
        self._clear_token_requested = False
        self.token_changed = False
        self.new_token_dpapi = baruc_token_dpapi

        self.baruc_timings_enabled = baruc_timings_enabled
        self._existing_timings_token_dpapi = baruc_timings_token_dpapi
        self.has_existing_timings_token = bool(baruc_timings_token_dpapi)
        self._clear_timings_token_requested = False
        self.timings_token_changed = False
        self.new_timings_token_dpapi = baruc_timings_token_dpapi
        self._test_thread: BarucFetchThread | None = None
        self._test_mode: str = "schedule"

        layout = QVBoxLayout()

        # --- Modo del cronómetro ---
        mode_group = QGroupBox("Modo del Cronómetro")
        mode_layout = QVBoxLayout()
        self.radio_reg = QRadioButton("Cuenta Regresiva (A cero)")
        self.radio_prog = QRadioButton("Cuenta Progresiva (Hacia arriba)")
        if current_mode == "Regresiva":
            self.radio_reg.setChecked(True)
        else:
            self.radio_prog.setChecked(True)
        mode_layout.addWidget(self.radio_reg)
        mode_layout.addWidget(self.radio_prog)
        mode_group.setLayout(mode_layout)
        layout.addWidget(mode_group)

        # --- Pantalla de proyección ---
        screen_group = QGroupBox("Escritorio / Pantalla de Proyección")
        screen_layout = QVBoxLayout()
        self.combo = QComboBox()
        screens = QApplication.screens()
        for i, screen in enumerate(screens):
            geom = screen.geometry()
            self.combo.addItem(f"Pantalla {i+1} ({geom.width()}x{geom.height()}) - {screen.name()}")

        if 0 <= current_target_idx < len(screens):
            self.combo.setCurrentIndex(current_target_idx)
        elif screens:
            self.combo.setCurrentIndex(len(screens) - 1)
        screen_layout.addWidget(self.combo)
        screen_group.setLayout(screen_layout)
        layout.addWidget(screen_group)

        # --- Conexión con Baruc ---
        baruc_group = QGroupBox("Conexión con Baruc (3 APIs independientes)")
        baruc_layout = QVBoxLayout()

        domain_row = QHBoxLayout()
        domain_lbl = QLabel("Dominio:")
        domain_lbl.setMinimumWidth(82)
        self.baruc_domain_input = QLineEdit(baruc_domain)
        self.baruc_domain_input.setMaxLength(253)
        self.baruc_domain_input.setPlaceholderText("ej. baruc.eliezercabrales.com")
        domain_row.addWidget(domain_lbl)
        domain_row.addWidget(self.baruc_domain_input)
        baruc_layout.addLayout(domain_row)

        domain_hint = QLabel("Solo el dominio de tu instancia de Baruc, sin https:// (conexión siempre sobre HTTPS).")
        domain_hint.setStyleSheet("font-size: 11px; color: #666666;")
        domain_hint.setWordWrap(True)
        baruc_layout.addWidget(domain_hint)

        # 1) API Programa Semanal (títulos y tiempos, sin nombres ni Zoom)
        self.chk_baruc_program = QCheckBox("1. Descargar programa semanal desde Baruc (solo títulos y minutos)")
        self.chk_baruc_program.setChecked(baruc_program_enabled)
        self.chk_baruc_program.toggled.connect(self._update_baruc_fields_state)
        baruc_layout.addWidget(self.chk_baruc_program)

        prog_tok_row = QHBoxLayout()
        prog_tok_lbl = QLabel("Token prog.:")
        prog_tok_lbl.setMinimumWidth(82)
        self.baruc_program_token_input = QLineEdit()
        self.baruc_program_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.baruc_program_token_input.setMaxLength(512)
        prog_tok_row.addWidget(prog_tok_lbl)
        prog_tok_row.addWidget(self.baruc_program_token_input)
        baruc_layout.addLayout(prog_tok_row)

        prog_status_row = QHBoxLayout()
        self.baruc_program_token_status = QLabel()
        self.baruc_program_token_status.setTextFormat(Qt.TextFormat.PlainText)
        self.btn_test_baruc_program = QPushButton("Probar programa")
        self.btn_test_baruc_program.clicked.connect(lambda: self._test_baruc_connection("program"))
        self.btn_clear_program_token = QPushButton("Borrar")
        self.btn_clear_program_token.clicked.connect(self._request_clear_program_token)
        prog_status_row.addWidget(self.baruc_program_token_status)
        prog_status_row.addStretch()
        prog_status_row.addWidget(self.btn_test_baruc_program)
        prog_status_row.addWidget(self.btn_clear_program_token)
        baruc_layout.addLayout(prog_status_row)

        # 2) API Participantes y Zoom (/api/v1/rahab)
        self.chk_baruc = QCheckBox("2. Mostrar participantes y modalidad Presencial / Zoom desde Baruc")
        self.chk_baruc.setChecked(baruc_enabled)
        self.chk_baruc.toggled.connect(self._update_baruc_fields_state)
        baruc_layout.addWidget(self.chk_baruc)

        token_row = QHBoxLayout()
        token_lbl = QLabel("Token Zoom:")
        token_lbl.setMinimumWidth(82)
        self.baruc_token_input = QLineEdit()
        self.baruc_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.baruc_token_input.setMaxLength(512)
        token_row.addWidget(token_lbl)
        token_row.addWidget(self.baruc_token_input)
        baruc_layout.addLayout(token_row)

        token_status_row = QHBoxLayout()
        self.baruc_token_status = QLabel()
        self.baruc_token_status.setTextFormat(Qt.TextFormat.PlainText)
        self.btn_test_baruc = QPushButton("Probar Zoom")
        self.btn_test_baruc.clicked.connect(lambda: self._test_baruc_connection("schedule"))
        self.btn_clear_token = QPushButton("Borrar")
        self.btn_clear_token.clicked.connect(self._request_clear_token)
        token_status_row.addWidget(self.baruc_token_status)
        token_status_row.addStretch()
        token_status_row.addWidget(self.btn_test_baruc)
        token_status_row.addWidget(self.btn_clear_token)
        baruc_layout.addLayout(token_status_row)

        self.baruc_test_status = QLabel("")
        self.baruc_test_status.setTextFormat(Qt.TextFormat.PlainText)
        self.baruc_test_status.setWordWrap(True)
        self.baruc_test_status.setStyleSheet("font-size: 11px; color: #666666;")
        baruc_layout.addWidget(self.baruc_test_status)

        # 3) API Informes de Tiempos (POST /api/v1/rahab/timings)
        self.chk_baruc_timings = QCheckBox(
            "3. Enviar informes de tiempos a Baruc (botón manual y automático al finalizar)"
        )
        self.chk_baruc_timings.setChecked(baruc_timings_enabled)
        self.chk_baruc_timings.toggled.connect(self._update_baruc_fields_state)
        baruc_layout.addWidget(self.chk_baruc_timings)

        timings_tok_row = QHBoxLayout()
        timings_tok_lbl = QLabel("Token inf.:")
        timings_tok_lbl.setMinimumWidth(82)
        self.baruc_timings_token_input = QLineEdit()
        self.baruc_timings_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.baruc_timings_token_input.setMaxLength(512)
        timings_tok_row.addWidget(timings_tok_lbl)
        timings_tok_row.addWidget(self.baruc_timings_token_input)
        baruc_layout.addLayout(timings_tok_row)

        timings_status_row = QHBoxLayout()
        self.baruc_timings_token_status = QLabel()
        self.baruc_timings_token_status.setTextFormat(Qt.TextFormat.PlainText)
        self.btn_clear_timings_token = QPushButton("Borrar")
        self.btn_clear_timings_token.clicked.connect(self._request_clear_timings_token)
        timings_status_row.addWidget(self.baruc_timings_token_status)
        timings_status_row.addStretch()
        timings_status_row.addWidget(self.btn_clear_timings_token)
        baruc_layout.addLayout(timings_status_row)

        baruc_group.setLayout(baruc_layout)
        layout.addWidget(baruc_group)

        # --- Versión y actualizaciones ---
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

        # --- Botones inferiores ---
        actions_row = QHBoxLayout()
        btn_save = QPushButton("Guardar y Cerrar")
        btn_save.setDefault(True)
        btn_save.clicked.connect(self.save_and_close)
        btn_cancel = QPushButton("Cancelar")
        btn_cancel.clicked.connect(self.reject)
        actions_row.addWidget(btn_save)
        actions_row.addWidget(btn_cancel)
        layout.addLayout(actions_row)

        self.setLayout(layout)
        self._refresh_token_status_ui()
        self._update_baruc_fields_state()
        self.adjustSize()

    def _refresh_token_status_ui(self):
        has_prog_saved = self.has_existing_program_token and not self._clear_program_token_requested
        if has_prog_saved:
            self.baruc_program_token_input.setPlaceholderText(
                "Token de programa guardado (escribe uno nuevo solo para reemplazarlo)"
            )
            self.baruc_program_token_status.setText("🔒 Token de programa protegido (Windows DPAPI)")
            self.baruc_program_token_status.setStyleSheet("font-size: 11px; color: #2E7D32;")
        elif self._clear_program_token_requested:
            self.baruc_program_token_input.setPlaceholderText("Introduce el token de programa (rahab_prog_...)")
            self.baruc_program_token_status.setText("El token de programa se eliminará al guardar.")
            self.baruc_program_token_status.setStyleSheet("font-size: 11px; color: #D97706;")
        else:
            self.baruc_program_token_input.setPlaceholderText("Token dedicado de programa (rahab_prog_...)")
            self.baruc_program_token_status.setText("Sin token de programa configurado.")
            self.baruc_program_token_status.setStyleSheet("font-size: 11px; color: #666666;")
        self.btn_clear_program_token.setEnabled(has_prog_saved)

        has_active_saved = self.has_existing_token and not self._clear_token_requested
        if has_active_saved:
            self.baruc_token_input.setPlaceholderText(
                "Token guardado (escribe uno nuevo solo si deseas reemplazarlo)"
            )
            self.baruc_token_status.setText("🔒 Token Zoom protegido (Windows DPAPI)")
            self.baruc_token_status.setStyleSheet("font-size: 11px; color: #2E7D32;")
        elif self._clear_token_requested:
            self.baruc_token_input.setPlaceholderText("Introduce un nuevo token (rahab_...)")
            self.baruc_token_status.setText("El token actual se eliminará al guardar.")
            self.baruc_token_status.setStyleSheet("font-size: 11px; color: #D97706;")
        else:
            self.baruc_token_input.setPlaceholderText("Token de participantes/Zoom (rahab_...)")
            self.baruc_token_status.setText("Sin token configurado.")
            self.baruc_token_status.setStyleSheet("font-size: 11px; color: #666666;")

        self.btn_clear_token.setEnabled(has_active_saved)

        has_timings_saved = self.has_existing_timings_token and not self._clear_timings_token_requested
        if has_timings_saved:
            self.baruc_timings_token_input.setPlaceholderText(
                "Token de informes guardado (escribe uno nuevo solo para reemplazarlo)"
            )
            self.baruc_timings_token_status.setText("🔒 Token de informes protegido (Windows DPAPI)")
            self.baruc_timings_token_status.setStyleSheet("font-size: 11px; color: #2E7D32;")
        elif self._clear_timings_token_requested:
            self.baruc_timings_token_input.setPlaceholderText("Introduce el token de informes (rahab_time_...)")
            self.baruc_timings_token_status.setText("El token de informes se eliminará al guardar.")
            self.baruc_timings_token_status.setStyleSheet("font-size: 11px; color: #D97706;")
        else:
            self.baruc_timings_token_input.setPlaceholderText("Token dedicado de informes (rahab_time_...)")
            self.baruc_timings_token_status.setText("Sin token de informes configurado.")
            self.baruc_timings_token_status.setStyleSheet("font-size: 11px; color: #666666;")
        self.btn_clear_timings_token.setEnabled(has_timings_saved)

    def _update_baruc_fields_state(self, _checked: bool = False):
        prog_on = self.chk_baruc_program.isChecked()
        zoom_on = self.chk_baruc.isChecked()
        any_baruc = prog_on or zoom_on

        self.baruc_domain_input.setEnabled(any_baruc)

        self.baruc_program_token_input.setEnabled(prog_on)
        self.btn_test_baruc_program.setEnabled(prog_on)
        has_prog_saved = self.has_existing_program_token and not self._clear_program_token_requested
        self.btn_clear_program_token.setEnabled(has_prog_saved)

        self.baruc_token_input.setEnabled(zoom_on)
        self.btn_test_baruc.setEnabled(zoom_on)
        has_active_saved = self.has_existing_token and not self._clear_token_requested
        self.btn_clear_token.setEnabled(has_active_saved)

        self.chk_baruc_timings.setEnabled(zoom_on)
        timings_on = zoom_on and self.chk_baruc_timings.isChecked()
        self.baruc_timings_token_input.setEnabled(timings_on)
        has_timings_saved = self.has_existing_timings_token and not self._clear_timings_token_requested
        self.btn_clear_timings_token.setEnabled(has_timings_saved)

    def _request_clear_program_token(self):
        self._clear_program_token_requested = True
        self.baruc_program_token_input.clear()
        self.baruc_test_status.setText("")
        self._refresh_token_status_ui()

    def _request_clear_token(self):
        self._clear_token_requested = True
        self.baruc_token_input.clear()
        self.baruc_test_status.setText("")
        self._refresh_token_status_ui()

    def _request_clear_timings_token(self):
        self._clear_timings_token_requested = True
        self.baruc_timings_token_input.clear()
        self._refresh_token_status_ui()

    def _stop_test_thread(self):
        if self._test_thread and self._test_thread.isRunning():
            _detach_running_thread(self._test_thread, wait_ms=1500)
            self._test_thread = None

    def _test_baruc_connection(self, mode: str = "schedule"):
        if self._test_thread and self._test_thread.isRunning():
            return

        try:
            domain = normalize_baruc_domain(self.baruc_domain_input.text())
        except ValueError as e:
            self.baruc_test_status.setText(str(e))
            self.baruc_test_status.setStyleSheet("font-size: 11px; color: #D9534F;")
            return

        self.baruc_domain_input.setText(domain)
        self._test_mode = mode

        if mode == "program":
            raw_new_token = clean_token(self.baruc_program_token_input.text())
            protected_token = "" if (raw_new_token or self._clear_program_token_requested) else self._existing_program_token_dpapi
            ep_label = "/api/v1/rahab/program"
        else:
            raw_new_token = clean_token(self.baruc_token_input.text())
            protected_token = "" if (raw_new_token or self._clear_token_requested) else self._existing_token_dpapi
            ep_label = "/api/v1/rahab"

        if not raw_new_token and not protected_token:
            self.baruc_test_status.setText("Introduce un token para probar la conexión.")
            self.baruc_test_status.setStyleSheet("font-size: 11px; color: #D9534F;")
            return

        self.btn_test_baruc.setEnabled(False)
        self.btn_test_baruc_program.setEnabled(False)
        self.baruc_test_status.setText(f"Probando conexión segura con https://{domain}{ep_label} ...")
        self.baruc_test_status.setStyleSheet("font-size: 11px; color: #666666;")

        self._test_thread = BarucFetchThread(
            domain=domain,
            plain_token=raw_new_token or None,
            protected_token=protected_token,
            mode=mode,
        )
        self._test_thread.finished_ok.connect(self._on_test_baruc_ok)
        self._test_thread.failed.connect(self._on_test_baruc_failed)
        self._test_thread.start()

    def _on_test_baruc_ok(self, data: dict):
        self.btn_test_baruc.setEnabled(self.chk_baruc.isChecked())
        self.btn_test_baruc_program.setEnabled(self.chk_baruc_program.isChecked())
        cong = str(data.get("congregation") or "Baruc").strip()
        date_fmt = str(data.get("date_formatted") or data.get("week_start") or "").strip()
        if self._test_mode == "program":
            count = len(data.get("parts") or [])
            extra = f" ({date_fmt} · {count} partes del programa)" if date_fmt else f" ({count} partes)"
        else:
            count = len(data.get("assignments") or [])
            extra = f" ({date_fmt} · {count} asignaciones)" if date_fmt else f" ({count} asignaciones)"
        self.baruc_test_status.setText(f"✓ Conexión correcta con {cong}{extra}.")
        self.baruc_test_status.setStyleSheet("font-size: 11px; color: #2E7D32;")

    def _on_test_baruc_failed(self, error_msg: str):
        self.btn_test_baruc.setEnabled(self.chk_baruc.isChecked())
        self.btn_test_baruc_program.setEnabled(self.chk_baruc_program.isChecked())
        self.baruc_test_status.setText(f"✗ {error_msg}")
        self.baruc_test_status.setStyleSheet("font-size: 11px; color: #D9534F;")

    def reject(self):
        self._stop_test_thread()
        self.baruc_program_token_input.clear()
        self.baruc_token_input.clear()
        self.baruc_timings_token_input.clear()
        super().reject()

    def closeEvent(self, event):
        self._stop_test_thread()
        self.baruc_program_token_input.clear()
        self.baruc_token_input.clear()
        self.baruc_timings_token_input.clear()
        super().closeEvent(event)

    def _show_plain_alert(self, icon: QMessageBox.Icon, title: str, text: str):
        box = QMessageBox(self)
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.exec()

    def save_and_close(self):
        self._stop_test_thread()

        baruc_program_enabled = self.chk_baruc_program.isChecked()
        raw_new_program_token = clean_token(self.baruc_program_token_input.text())
        baruc_enabled = self.chk_baruc.isChecked()
        raw_domain = self.baruc_domain_input.text().strip()
        raw_new_token = clean_token(self.baruc_token_input.text())
        baruc_timings_enabled = baruc_enabled and self.chk_baruc_timings.isChecked()
        raw_new_timings_token = clean_token(self.baruc_timings_token_input.text())
        any_baruc_enabled = baruc_program_enabled or baruc_enabled

        # 1. Validar todos los campos ANTES de cifrar o limpiar ninguna caja de texto
        normalized_domain = ""
        if any_baruc_enabled:
            try:
                normalized_domain = normalize_baruc_domain(raw_domain)
            except ValueError as e:
                self._show_plain_alert(QMessageBox.Icon.Warning, "Dominio de Baruc", str(e))
                self.baruc_domain_input.setFocus()
                return
        elif raw_domain:
            try:
                normalized_domain = normalize_baruc_domain(raw_domain)
            except ValueError:
                normalized_domain = ""

        has_program_token_after_save = bool(raw_new_program_token) or (
            self.has_existing_program_token and not self._clear_program_token_requested
        )
        if baruc_program_enabled and not has_program_token_after_save:
            self._show_plain_alert(
                QMessageBox.Icon.Warning,
                "Token de programa requerido",
                "Para descargar el programa semanal desde Baruc debes introducir el token dedicado (rahab_prog_...).",
            )
            self.baruc_program_token_input.setFocus()
            return

        has_token_after_save = bool(raw_new_token) or (
            self.has_existing_token and not self._clear_token_requested
        )
        if baruc_enabled and not has_token_after_save:
            self._show_plain_alert(
                QMessageBox.Icon.Warning,
                "Token de Baruc requerido",
                "Para mostrar participantes y modalidad desde Baruc debes introducir el token de acceso (rahab_...).",
            )
            self.baruc_token_input.setFocus()
            return

        has_timings_token_after_save = bool(raw_new_timings_token) or (
            self.has_existing_timings_token and not self._clear_timings_token_requested
        )
        if baruc_timings_enabled and not has_timings_token_after_save:
            self._show_plain_alert(
                QMessageBox.Icon.Warning,
                "Token de informes requerido",
                "Para activar el envío de informes de tiempos a Baruc debes introducir el token dedicado (rahab_time_...).",
            )
            self.baruc_timings_token_input.setFocus()
            return

        # 2. Cifrar nuevos tokens antes de modificar estado
        protected_program = None
        if raw_new_program_token:
            try:
                protected_program = protect_token(
                    raw_new_program_token,
                    entropy=DPAPI_PROGRAM_ENTROPY,
                )
            except Exception as e:
                self._show_plain_alert(
                    QMessageBox.Icon.Critical,
                    "Error al proteger el token de programa",
                    f"No se pudo guardar el token de programa de forma segura:\n{e}",
                )
                return

        protected_main = None
        if raw_new_token:
            try:
                protected_main = protect_token(raw_new_token)
            except Exception as e:
                self._show_plain_alert(
                    QMessageBox.Icon.Critical,
                    "Error al proteger el token",
                    f"No se pudo guardar el token de forma segura:\n{e}",
                )
                return

        protected_timings = None
        if raw_new_timings_token:
            try:
                protected_timings = protect_token(
                    raw_new_timings_token,
                    entropy=DPAPI_TIMINGS_ENTROPY,
                )
            except Exception as e:
                self._show_plain_alert(
                    QMessageBox.Icon.Critical,
                    "Error al proteger el token de informes",
                    f"No se pudo guardar el token de informes de forma segura:\n{e}",
                )
                return

        # 3. Aplicar cambios y limpiar campos sensibles
        if protected_program is not None:
            self.new_program_token_dpapi = protected_program
            self.program_token_changed = True
            self.baruc_program_token_input.clear()
        elif self._clear_program_token_requested:
            self.new_program_token_dpapi = ""
            self.program_token_changed = True

        if protected_main is not None:
            self.new_token_dpapi = protected_main
            self.token_changed = True
            self.baruc_token_input.clear()
        elif self._clear_token_requested:
            self.new_token_dpapi = ""
            self.token_changed = True

        if protected_timings is not None:
            self.new_timings_token_dpapi = protected_timings
            self.timings_token_changed = True
            self.baruc_timings_token_input.clear()
        elif self._clear_timings_token_requested:
            self.new_timings_token_dpapi = ""
            self.timings_token_changed = True

        self.mode = "Regresiva" if self.radio_reg.isChecked() else "Progresiva"
        self.target_idx = self.combo.currentIndex()
        self.baruc_program_enabled = baruc_program_enabled
        self.baruc_enabled = baruc_enabled
        self.baruc_domain = normalized_domain
        self.baruc_timings_enabled = baruc_timings_enabled
        self.accept()


class StopwatchApp(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"Rahab v{APP_VERSION}")
        self.setWindowIcon(QIcon(_resource_path("rahab_icon.ico")))
        self.resize(780, 600)

        self.config_file = self._resolve_config_path()

        self.timer_mode = "Progresiva"
        self.target_monitor_idx = -1
        self.baruc_program_enabled = False
        self.baruc_program_token_dpapi = ""
        self.baruc_enabled = False
        self.baruc_domain = ""
        self.baruc_token_dpapi = ""
        self.baruc_timings_enabled = False
        self.baruc_timings_token_dpapi = ""
        self.is_weekend_session = datetime.now().weekday() in (5, 6)
        self._last_auto_report_fingerprint = None
        self._pending_auto_resend = False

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

        if self.baruc_enabled:
            self.resize(980, 620)

        self.assignments = []
        self.scraper_thread = None
        self.baruc_fetch_thread = None
        self.baruc_report_thread = None
        self.update_check_thread = None
        self.update_download_thread = None
        self.update_progress_dialog = None
        self._startup_update_retried = False

        self.init_ui()
        self.refresh_table()

        self.start_fetch_assignments(is_manual=False)
        QTimer.singleShot(1200, lambda: self.check_updates(is_manual=False))

        if len(QApplication.screens()) > 1:
            QTimer.singleShot(500, self.open_second_screen)

    def _resolve_config_path(self) -> str:
        appdata = os.environ.get("APPDATA")
        if appdata:
            return os.path.join(appdata, "Rahab", "rahab_config.json")
        return "rahab_config.json"

    def _col_planned(self) -> int:
        return 3 if self.baruc_enabled else 1

    def _col_real(self) -> int:
        return 4 if self.baruc_enabled else 2

    def _configure_table_columns(self):
        if self.baruc_enabled:
            self.table.setColumnCount(5)
            self.table.setHorizontalHeaderLabels(["Asignación", "Asignado", "Modalidad", "Previsto", "Real"])
            header = self.table.horizontalHeader()
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        else:
            self.table.setColumnCount(3)
            self.table.setHorizontalHeaderLabels(["Asignación", "Previsto", "Real"])
            header = self.table.horizontalHeader()
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)

    def start_fetch_assignments(self, is_manual=False):
        if self.scraper_thread and self.scraper_thread.isRunning():
            return

        self.btn_refresh.setEnabled(False)
        self.btn_refresh.setText("⏳ Actualizando...")
        if self.baruc_program_enabled or self.baruc_enabled:
            self.sync_status_label.setText("Conectando con Baruc...")
        else:
            self.sync_status_label.setText("Cargando plantilla local...")
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #666666;")

        self.scraper_thread = ScraperThread(
            is_manual=is_manual,
            baruc_program_enabled=self.baruc_program_enabled,
            baruc_program_token_dpapi=self.baruc_program_token_dpapi,
            baruc_enabled=self.baruc_enabled,
            baruc_domain=self.baruc_domain,
            baruc_token_dpapi=self.baruc_token_dpapi,
        )
        self.scraper_thread.data_fetched.connect(self.on_data_fetched)
        self.scraper_thread.start()

    def start_baruc_enrich_only(self, is_manual: bool = False):
        """Enriquece en segundo plano las asignaciones actuales desde Baruc sin parar el cronómetro ni borrar tiempos."""
        if not self.baruc_enabled:
            return
        if self.is_weekend_session:
            if is_manual:
                self._show_plain_message(
                    QMessageBox.Icon.Information,
                    "Reunión de fin de semana",
                    "En la reunión de fin de semana (Discurso Público y Atalaya) no se sincronizan participantes de Vida y Ministerio.",
                )
            return
        if not self.baruc_domain or not self.baruc_token_dpapi:
            if is_manual:
                QMessageBox.warning(
                    self,
                    "Baruc sin configurar",
                    "Configura el dominio y el token de Baruc en ⚙ Ajustes."
                )
            return
        if self.baruc_fetch_thread and self.baruc_fetch_thread.isRunning():
            return

        self._baruc_enrich_is_manual = is_manual
        self.btn_refresh_baruc.setEnabled(False)
        self.btn_refresh_baruc.setText("⏳ Baruc...")
        self.sync_status_label.setText("Actualizando participantes desde Baruc...")
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #666666;")

        self.baruc_fetch_thread = BarucFetchThread(
            domain=self.baruc_domain,
            protected_token=self.baruc_token_dpapi,
        )
        self.baruc_fetch_thread.finished_ok.connect(self._on_baruc_enrich_ok)
        self.baruc_fetch_thread.failed.connect(self._on_baruc_enrich_failed)
        self.baruc_fetch_thread.start()

    def _on_baruc_enrich_ok(self, baruc_data: dict):
        self.btn_refresh_baruc.setEnabled(True)
        self.btn_refresh_baruc.setText("↻ Baruc")
        if not self.baruc_enabled:
            return
        selected_row = self.table.currentRow()
        self.assignments = enrich_assignments_with_baruc(self.assignments, baruc_data)
        self.refresh_table()
        if 0 <= selected_row < len(self.assignments):
            self.table.selectRow(selected_row)
        cong = str(baruc_data.get("congregation") or "Baruc").strip()
        visit_tag = " · Visita de circuito" if baruc_data.get("is_circuit_visit") else ""
        now_str = datetime.now().strftime("%H:%M:%S")
        self.sync_status_label.setText(f"Participantes actualizados desde Baruc — {cong}{visit_tag} ({now_str}).")
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #2E7D32;")

    def _show_plain_message(
        self,
        icon: QMessageBox.Icon,
        title: str,
        text: str,
        buttons: QMessageBox.StandardButton = QMessageBox.StandardButton.Ok,
        default_button: QMessageBox.StandardButton = QMessageBox.StandardButton.Ok,
    ) -> QMessageBox.StandardButton:
        """Muestra un QMessageBox forzando texto plano (sin interpretar HTML externo)."""
        box = QMessageBox(self)
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        box.setStandardButtons(buttons)
        box.setDefaultButton(default_button)
        return QMessageBox.StandardButton(box.exec())

    def _on_baruc_enrich_failed(self, error_msg: str):
        self.btn_refresh_baruc.setEnabled(True)
        self.btn_refresh_baruc.setText("↻ Baruc")
        if not self.baruc_enabled:
            return
        self.sync_status_label.setText(f"Baruc: {error_msg}")
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #D97706;")
        if getattr(self, "_baruc_enrich_is_manual", False):
            self._show_plain_message(
                QMessageBox.Icon.Warning,
                "Error al consultar Baruc",
                f"No se pudieron actualizar los participantes desde Baruc:\n\n{error_msg}",
            )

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

    def on_data_fetched(self, raw_data, is_weekend, success, is_manual, baruc_data, baruc_error, program_meta=None):
        self.btn_refresh.setEnabled(True)
        self.btn_refresh.setText("↻ Actualizar")

        if self.is_running:
            self.sync_status_label.setText(
                "Cronómetro en marcha: actualización en segundo plano omitida para no interrumpir la medición."
            )
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #D97706;")
            return

        used_baruc_schedule_fallback = False
        items = list(raw_data)
        special_override = ""
        if isinstance(program_meta, dict) and program_meta.get("special_override"):
            special_override = str(program_meta.get("special_override") or "").strip()
        elif isinstance(baruc_data, dict) and baruc_data.get("special_override"):
            special_override = str(baruc_data.get("special_override") or "").strip()

        if not is_weekend and not success and not special_override:
            if self.baruc_enabled and isinstance(baruc_data, dict):
                baruc_items = build_assignments_from_baruc(baruc_data)
                if baruc_items:
                    items = baruc_items
                    used_baruc_schedule_fallback = True

            if not used_baruc_schedule_fallback and is_manual and (self.baruc_program_enabled or self.baruc_enabled):
                self.sync_status_label.setText(f"No se pudo descargar desde Baruc: {baruc_error or 'sin respuesta'}.")
                self.sync_status_label.setStyleSheet("font-size: 11px; color: #D9534F;")
                self._show_plain_message(
                    QMessageBox.Icon.Warning,
                    "Error al consultar Baruc",
                    f"No se pudo descargar el programa semanal desde Baruc.\n\n{baruc_error or 'Comprueba el dominio y el token de programa en ⚙ Ajustes.'}",
                )
                return

        if not is_weekend:
            if special_override:
                items = [{"title": special_override, "duration_mins": 30}]
            else:
                if not success and not used_baruc_schedule_fallback:
                    items = [
                        {"title": "1. Discurso de Tesoros de la Biblia", "duration_mins": 10},
                        {"title": "2. Busquemos perlas escondidas", "duration_mins": 10},
                        {"title": "3. Lectura de la Biblia", "duration_mins": 4},
                    ]
                items.insert(0, {"title": "Palabras de introducción", "duration_mins": 1})
                items.append({"title": "Palabras de conclusión", "duration_mins": 3})

        built_assignments = [
            {
                "title": str(item["title"]),
                "duration_mins": max(1, min(600, int(float(item.get("duration_mins", 1))))),
                "actual_seconds": 0.0,
                "assignee": str(item.get("assignee") or ""),
                "modality": str(item.get("modality") or ""),
                "is_zoom": bool(item.get("is_zoom", False)),
                "aux_assignee": str(item.get("aux_assignee") or ""),
                "baruc_start_time": str(item.get("baruc_start_time") or ""),
            }
            for item in items
        ]

        if not is_weekend and not special_override and self.baruc_enabled and isinstance(baruc_data, dict):
            built_assignments = enrich_assignments_with_baruc(built_assignments, baruc_data)

        self.assignments = built_assignments
        self.active_row_index = -1
        self.is_weekend_session = bool(is_weekend)
        self._last_auto_report_fingerprint = None
        self._pending_auto_resend = False
        self.btn_refresh_baruc.setVisible(self.baruc_enabled and not self.is_weekend_session)

        self.refresh_table()
        if self.assignments:
            self.table.selectRow(0)
            self.on_assignment_selected()

        now_str = datetime.now().strftime("%H:%M:%S")
        if is_weekend:
            self.sync_status_label.setText("Reunión de fin de semana cargada.")
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #2E7D32;")
        elif special_override:
            self.sync_status_label.setText(f"Semana especial en Baruc: {special_override} ({now_str}).")
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #D97706;")
        elif success:
            cong = str((program_meta or baruc_data or {}).get("congregation") or "Baruc").strip()
            visit_tag = " · Visita de circuito" if (program_meta or baruc_data or {}).get("is_circuit_visit") else ""
            if self.baruc_enabled and isinstance(baruc_data, dict):
                self.sync_status_label.setText(
                    f"Programa y participantes sincronizados desde Baruc — {cong}{visit_tag} ({now_str})."
                )
                self.sync_status_label.setStyleSheet("font-size: 11px; color: #2E7D32;")
            elif baruc_error:
                self.sync_status_label.setText(
                    f"Programa descargado de Baruc ({now_str}) · Aviso: {baruc_error}"
                )
                self.sync_status_label.setStyleSheet("font-size: 11px; color: #D97706;")
            else:
                self.sync_status_label.setText(f"Programa descargado desde Baruc — {cong}{visit_tag} ({now_str}).")
                self.sync_status_label.setStyleSheet("font-size: 11px; color: #2E7D32;")
        elif used_baruc_schedule_fallback:
            cong = str((baruc_data or {}).get("congregation") or "Baruc").strip()
            self.sync_status_label.setText(
                f"Sincronizado desde Baruc (API participantes) — {cong} ({now_str})."
            )
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #2E7D32;")
        elif self.baruc_program_enabled or self.baruc_enabled:
            self.sync_status_label.setText(
                f"Sin conexión con Baruc ({baruc_error or 'valores por defecto'}). Pulsa Actualizar para reintentar."
            )
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #D97706;")
        else:
            self.sync_status_label.setText(
                "Modo local (sin Baruc). Activa la API de Programa de Baruc en ⚙ Ajustes o edita manualmente."
            )
            self.sync_status_label.setStyleSheet("font-size: 11px; color: #666666;")

    def check_updates(self, is_manual=False):
        if self.update_check_thread and self.update_check_thread.isRunning():
            return

        self.update_check_thread = UpdateCheckThread(is_manual=is_manual)
        self.update_check_thread.update_checked.connect(self.on_update_checked)
        self.update_check_thread.start()

    def on_update_checked(self, update_info, is_manual, reached_server=True):
        if not update_info:
            if is_manual:
                if not reached_server:
                    QMessageBox.warning(
                        self,
                        "Sin conexión",
                        "No se pudo conectar con GitHub para comprobar si hay actualizaciones.\n\n"
                        "Comprueba tu conexión a internet e inténtalo de nuevo."
                    )
                else:
                    QMessageBox.information(
                        self,
                        "Actualizaciones",
                        f"Ya tienes instalada la última versión disponible (v{APP_VERSION})."
                    )
            elif not reached_server and not self._startup_update_retried:
                # Reintento silencioso por si el Wi-Fi del salón aún estaba conectando al arrancar
                self._startup_update_retried = True
                QTimer.singleShot(
                    15000,
                    lambda: (not self.is_running) and self.check_updates(is_manual=False),
                )
            return

        new_ver = update_info.get("version", "")
        notes = update_info.get("notes", "")
        notes_block = f"\n\nNovedades:\n{notes}" if notes else ""

        self.raise_()
        self.activateWindow()

        reply = self._show_plain_message(
            QMessageBox.Icon.Question,
            "Nueva versión disponible",
            f"Hay una nueva versión de Rahab disponible en el repositorio.\n\n"
            f"Versión actual: v{APP_VERSION}\n"
            f"Nueva versión: v{new_ver}{notes_block}\n\n"
            f"¿Deseas actualizar ahora?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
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

        expected_sha256 = update_info.get("sha256")
        self.update_download_thread = UpdateDownloadThread(
            download_url=update_info["download_url"],
            dest_path=new_exe_path,
            expected_sha256=expected_sha256,
        )
        self.update_download_thread.progress.connect(self._on_update_download_progress)
        self.update_download_thread.finished_ok.connect(
            lambda path: self._on_update_download_finished(path, current_exe, expected_sha256)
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

    def _on_update_download_finished(
        self,
        new_exe_path: str,
        current_exe: str,
        expected_sha256: str | None = None,
    ):
        if self.update_progress_dialog:
            self.update_progress_dialog.close()
            self.update_progress_dialog = None

        try:
            launch_windows_updater(new_exe_path, current_exe, os.getpid(), expected_sha256=expected_sha256)
        except Exception as e:
            self._show_plain_message(
                QMessageBox.Icon.Critical,
                "Error al aplicar actualización",
                f"La descarga terminó, pero no se pudo iniciar el actualizador:\n{e}",
            )
            return

        if self.display_window and self.display_window.isVisible():
            self.display_window.close()
        QApplication.quit()

    def _on_update_download_failed(self, error_msg: str):
        if self.update_progress_dialog:
            self.update_progress_dialog.close()
            self.update_progress_dialog = None

        self._show_plain_message(
            QMessageBox.Icon.Warning,
            "Error al actualizar",
            f"No se pudo completar la descarga de la actualización:\n{error_msg}",
        )

    def closeEvent(self, event):
        if self.baruc_report_thread and self.baruc_report_thread.isRunning():
            wait_dlg = QProgressDialog(
                "Finalizando envío del informe de tiempos a Baruc...",
                None,
                0,
                0,
                self,
            )
            wait_dlg.setWindowTitle("Enviando informe")
            wait_dlg.setWindowModality(Qt.WindowModality.ApplicationModal)
            wait_dlg.setMinimumDuration(0)
            wait_dlg.show()
            deadline = time.monotonic() + 12.0
            while self.baruc_report_thread.isRunning() and time.monotonic() < deadline:
                QApplication.processEvents()
                self.baruc_report_thread.wait(50)
            wait_dlg.close()

        for thread in (
            self.scraper_thread,
            self.baruc_fetch_thread,
            self.baruc_report_thread,
            self.update_check_thread,
            self.update_download_thread,
        ):
            _detach_running_thread(thread, wait_ms=1000)
        if self.display_window and self.display_window.isVisible():
            self.display_window.close()
        event.accept()

    def load_config(self):
        app_dir = os.path.dirname(
            os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)
        )
        legacy_path = os.path.join(app_dir, "rahab_config.json")
        candidate_paths = [self.config_file]
        if os.path.abspath(self.config_file) != os.path.abspath(legacy_path):
            candidate_paths.append(legacy_path)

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
                        prog_enabled = data.get("baruc_program_enabled", False)
                        if isinstance(prog_enabled, bool):
                            self.baruc_program_enabled = prog_enabled
                        prog_token_dpapi = data.get("baruc_program_token_dpapi", "")
                        if isinstance(prog_token_dpapi, str) and prog_token_dpapi.strip():
                            self.baruc_program_token_dpapi = prog_token_dpapi.strip()
                        enabled = data.get("baruc_enabled", False)
                        if isinstance(enabled, bool):
                            self.baruc_enabled = enabled
                        raw_domain = data.get("baruc_domain", "")
                        if isinstance(raw_domain, str) and raw_domain.strip():
                            try:
                                self.baruc_domain = normalize_baruc_domain(raw_domain)
                            except ValueError:
                                self.baruc_domain = ""
                        token_dpapi = data.get("baruc_token_dpapi", "")
                        if isinstance(token_dpapi, str) and token_dpapi.strip():
                            self.baruc_token_dpapi = token_dpapi.strip()
                        timings_enabled = data.get("baruc_timings_enabled", False)
                        if isinstance(timings_enabled, bool):
                            self.baruc_timings_enabled = timings_enabled
                        timings_token_dpapi = data.get("baruc_timings_token_dpapi", "")
                        if isinstance(timings_token_dpapi, str) and timings_token_dpapi.strip():
                            self.baruc_timings_token_dpapi = timings_token_dpapi.strip()
                    break
                except Exception:
                    pass

        screens = QApplication.screens()
        if screens and (self.target_monitor_idx < 0 or self.target_monitor_idx >= len(screens)):
            self.target_monitor_idx = len(screens) - 1

    def save_config(self):
        data = {
            "timer_mode": self.timer_mode,
            "target_monitor_idx": self.target_monitor_idx,
            "baruc_program_enabled": self.baruc_program_enabled,
            "baruc_program_token_dpapi": self.baruc_program_token_dpapi,
            "baruc_enabled": self.baruc_enabled,
            "baruc_domain": self.baruc_domain,
            "baruc_token_dpapi": self.baruc_token_dpapi,
            "baruc_timings_enabled": self.baruc_timings_enabled,
            "baruc_timings_token_dpapi": self.baruc_timings_token_dpapi,
        }
        tmp_path = self.config_file + ".tmp"
        try:
            parent_dir = os.path.dirname(self.config_file)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.config_file)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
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

        self.btn_refresh_baruc = QPushButton("↻ Baruc")
        self.btn_refresh_baruc.setToolTip(
            "Actualizar solo participantes y modalidad (Presencial/Zoom) desde Baruc sin parar el cronómetro ni perder tiempos"
        )
        self.btn_refresh_baruc.clicked.connect(lambda: self.start_baruc_enrich_only(is_manual=True))
        self.btn_refresh_baruc.setVisible(self.baruc_enabled and not self.is_weekend_session)
        assignments_header.addWidget(self.btn_refresh_baruc)

        self.btn_refresh = QPushButton("↻ Actualizar")
        self.btn_refresh.setToolTip("Volver a descargar el programa semanal desde Baruc")
        self.btn_refresh.clicked.connect(self.refresh_assignments)
        assignments_header.addWidget(self.btn_refresh)
        left_panel.addLayout(assignments_header)

        self.sync_status_label = QLabel("")
        self.sync_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #666666;")
        left_panel.addWidget(self.sync_status_label)

        self.table = QTableWidget(0, 5 if self.baruc_enabled else 3)
        self._configure_table_columns()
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

        self.btn_send_baruc_report = QPushButton("📤 Enviar informe a Baruc")
        self.btn_send_baruc_report.setMinimumHeight(38)
        self.btn_send_baruc_report.setToolTip(
            "Enviar manualmente los tiempos medidos de esta reunión al Área Ancianos de Baruc"
        )
        self.btn_send_baruc_report.clicked.connect(self.send_report_manual)
        self.btn_send_baruc_report.setVisible(self._can_send_baruc_report())

        right_panel.addWidget(self.btn_toggle)
        right_panel.addWidget(self.btn_edit_time)
        right_panel.addWidget(btn_reset)
        right_panel.addSpacing(12)
        right_panel.addWidget(btn_screen)
        right_panel.addWidget(self.btn_send_baruc_report)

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

    def _build_baruc_tooltip(self, item: dict) -> str:
        parts = []
        assignee = str(item.get("assignee") or "").strip()
        if assignee:
            parts.append(f"Sala Principal: {assignee}")
        modality = str(item.get("modality") or "").strip().lower()
        if modality == "zoom" or item.get("is_zoom"):
            parts.append("Modalidad: Zoom")
        elif modality == "presencial":
            parts.append("Modalidad: Presencial")
        aux = str(item.get("aux_assignee") or "").strip()
        if aux:
            parts.append(f"Sala Auxiliar: {aux}")
        start_time = str(item.get("baruc_start_time") or "").strip()
        if start_time:
            parts.append(f"Hora prevista: {start_time}")
        return "\n".join(parts)

    def refresh_table(self):
        expected_cols = 5 if self.baruc_enabled else 3
        self.table.blockSignals(True)
        if self.table.columnCount() != expected_cols:
            self._configure_table_columns()

        self.table.setRowCount(len(self.assignments))
        col_planned = self._col_planned()
        col_real = self._col_real()

        for row, item in enumerate(self.assignments):
            title_item = QTableWidgetItem(item["title"])
            self.table.setItem(row, 0, title_item)

            if self.baruc_enabled:
                tooltip = self._build_baruc_tooltip(item)
                if tooltip:
                    title_item.setToolTip(tooltip)

                assignee_text = str(item.get("assignee") or "").strip() or "—"
                assignee_item = QTableWidgetItem(assignee_text)
                if assignee_text == "—":
                    assignee_item.setForeground(QBrush(QColor("#888888")))
                if tooltip:
                    assignee_item.setToolTip(tooltip)
                self.table.setItem(row, 1, assignee_item)

                modality = str(item.get("modality") or "").strip().lower()
                is_zoom = bool(item.get("is_zoom", False)) or modality == "zoom"
                if is_zoom:
                    mod_item = QTableWidgetItem("Zoom")
                    mod_font = QFont()
                    mod_font.setBold(True)
                    mod_item.setFont(mod_font)
                    mod_item.setForeground(QBrush(QColor("#1565C0")))
                    mod_item.setBackground(QBrush(QColor("#E3F2FD")))
                elif modality == "presencial":
                    mod_item = QTableWidgetItem("Presencial")
                    mod_item.setForeground(QBrush(QColor("#2E7D32")))
                    mod_item.setBackground(QBrush(QColor("#E8F5E9")))
                else:
                    mod_item = QTableWidgetItem("—")
                    mod_item.setForeground(QBrush(QColor("#888888")))
                mod_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if tooltip:
                    mod_item.setToolTip(tooltip)
                self.table.setItem(row, 2, mod_item)

            planned_item = QTableWidgetItem(f"{int(item['duration_mins'])} min")
            planned_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, col_planned, planned_item)

            item_actual = QTableWidgetItem(self._format_actual_time(item["actual_seconds"]))
            item_actual.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, col_real, item_actual)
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
        if column == self._col_real():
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
                self.last_update_time = time.monotonic()

            item = self.table.item(row, self._col_real())
            if item:
                item.setText(self._format_actual_time(new_seconds))

            self.update_interfaces()

            if start_now and not self.is_running:
                self.table.selectRow(row)
                self.toggle()
            elif not self.is_running:
                self._maybe_auto_send_report()

    def add_slot(self):
        dialog = AddEditDialog(self, baruc_enabled=self.baruc_enabled)
        if dialog.exec():
            title, dur, assignee, modality = dialog.get_data()
            if title and dur:
                self.assignments.append({
                    "title": title,
                    "duration_mins": int(dur),
                    "actual_seconds": 0.0,
                    "assignee": assignee or "",
                    "modality": modality or "",
                    "is_zoom": (modality or "").lower() == "zoom",
                    "aux_assignee": "",
                    "baruc_start_time": "",
                })
                self.refresh_table()
                self.table.selectRow(len(self.assignments) - 1)

    def edit_slot(self):
        row = self.table.currentRow()
        if row >= 0:
            task = self.assignments[row]
            dialog = AddEditDialog(
                self,
                task["title"],
                int(task["duration_mins"]),
                baruc_enabled=self.baruc_enabled,
                assignee=str(task.get("assignee") or ""),
                modality=str(task.get("modality") or ""),
            )
            if dialog.exec():
                title, dur, assignee, modality = dialog.get_data()
                if title and dur:
                    self.assignments[row]["title"] = title
                    self.assignments[row]["duration_mins"] = int(dur)
                    if self.baruc_enabled:
                        self.assignments[row]["assignee"] = assignee or ""
                        self.assignments[row]["modality"] = modality or ""
                        self.assignments[row]["is_zoom"] = (modality or "").lower() == "zoom"
                    self.refresh_table()
                    self.table.selectRow(row)
                    if self.is_running and row == self.active_row_index:
                        self.total_duration = float(int(dur) * 60)
                        self.time_left = self.total_duration - self.time_elapsed
                        self.update_interfaces()
                    else:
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
        prev_monitor = self.target_monitor_idx
        prev_baruc_program_enabled = self.baruc_program_enabled
        prev_baruc_enabled = self.baruc_enabled
        prev_baruc_domain = self.baruc_domain

        dialog = SettingsDialog(
            self,
            self.timer_mode,
            self.target_monitor_idx,
            baruc_program_enabled=self.baruc_program_enabled,
            baruc_program_token_dpapi=self.baruc_program_token_dpapi,
            baruc_enabled=self.baruc_enabled,
            baruc_domain=self.baruc_domain,
            baruc_token_dpapi=self.baruc_token_dpapi,
            baruc_timings_enabled=self.baruc_timings_enabled,
            baruc_timings_token_dpapi=self.baruc_timings_token_dpapi,
        )
        if dialog.exec():
            self.timer_mode = dialog.mode
            self.target_monitor_idx = dialog.target_idx
            self.baruc_program_enabled = dialog.baruc_program_enabled
            if dialog.program_token_changed:
                self.baruc_program_token_dpapi = dialog.new_program_token_dpapi
            self.baruc_enabled = dialog.baruc_enabled
            self.baruc_domain = dialog.baruc_domain
            if dialog.token_changed:
                self.baruc_token_dpapi = dialog.new_token_dpapi
            self.baruc_timings_enabled = dialog.baruc_timings_enabled
            if dialog.timings_token_changed:
                self.baruc_timings_token_dpapi = dialog.new_timings_token_dpapi

            self.save_config()

            self.btn_refresh_baruc.setVisible(self.baruc_enabled and not self.is_weekend_session)
            self.btn_send_baruc_report.setVisible(self._can_send_baruc_report())

            selected_row = self.table.currentRow()
            if self.baruc_enabled and self.width() < 960:
                self.resize(980, max(self.height(), 600))
            self.refresh_table()
            if 0 <= selected_row < len(self.assignments):
                self.table.selectRow(selected_row)

            if not self.is_running:
                row = self.table.currentRow()
                if row >= 0:
                    self.sync_timer_from_row(row)
                else:
                    self.reset_timer_state()
            else:
                self.update_interfaces()

            if self.target_monitor_idx != prev_monitor:
                if self.display_window and self.display_window.isVisible():
                    self.display_window.close()
                self.open_second_screen()
            elif not (self.display_window and self.display_window.isVisible()) and len(QApplication.screens()) > 1:
                self.open_second_screen()

            baruc_config_changed = (
                self.baruc_program_enabled != prev_baruc_program_enabled
                or self.baruc_enabled != prev_baruc_enabled
                or self.baruc_domain != prev_baruc_domain
                or dialog.program_token_changed
                or dialog.token_changed
            )
            any_baruc_now = self.baruc_program_enabled or self.baruc_enabled
            any_baruc_prev = prev_baruc_program_enabled or prev_baruc_enabled
            if any_baruc_now and baruc_config_changed:
                has_recorded_times = any(a.get("actual_seconds", 0.0) > 0 for a in self.assignments)
                if self.is_running or has_recorded_times:
                    if self.baruc_enabled and not self.is_weekend_session:
                        self.start_baruc_enrich_only()
                else:
                    self.start_fetch_assignments(is_manual=False)
            elif not any_baruc_now and any_baruc_prev:
                self.sync_status_label.setText("Conexión con Baruc desactivada.")
                self.sync_status_label.setStyleSheet("font-size: 11px; color: #666666;")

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

        if self.is_msg_visible:
            self.display_window.msg_label.setText(self.msg_input.text().strip())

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
        self.time_elapsed = 0.0
        self.time_left = self.total_duration
        self.update_interfaces()

    def _can_send_baruc_report(self) -> bool:
        return bool(
            self.baruc_enabled
            and self.baruc_timings_enabled
            and self.baruc_domain
            and self.baruc_timings_token_dpapi
        )

    def _all_blocks_timed(self) -> bool:
        return bool(self.assignments) and all(
            float(a.get("actual_seconds", 0.0)) > 0.0 for a in self.assignments
        )

    def _report_fingerprint(self) -> tuple:
        return tuple(
            (str(a.get("title") or ""), int(round(float(a.get("actual_seconds", 0.0)))))
            for a in self.assignments
        )

    def _maybe_auto_send_report(self):
        if self.is_running or not self._can_send_baruc_report() or not self._all_blocks_timed():
            return
        fp = self._report_fingerprint()
        if fp == self._last_auto_report_fingerprint:
            return
        if self.baruc_report_thread and self.baruc_report_thread.isRunning():
            # Hay un envío previo en curso: encolar reenvío automático cuando termine
            self._pending_auto_resend = True
            return
        if self._send_report_to_baruc(is_auto=True):
            self._last_auto_report_fingerprint = fp

    def send_report_manual(self):
        if not self._can_send_baruc_report():
            self._show_plain_message(
                QMessageBox.Icon.Warning,
                "Conexión con Baruc no configurada",
                "Activa la conexión con Baruc y configura el token de informes en ⚙ Ajustes.",
            )
            return
        if self.is_running:
            QMessageBox.warning(
                self,
                "Cronómetro en marcha",
                "Detén el cronómetro antes de enviar el informe a Baruc.",
            )
            return
        if not self.assignments:
            QMessageBox.information(self, "Sin asignaciones", "No hay bloques en la lista para enviar.")
            return

        missing = sum(1 for a in self.assignments if float(a.get("actual_seconds", 0.0)) <= 0.0)
        if missing > 0:
            reply = QMessageBox.question(
                self,
                "Enviar informe parcial a Baruc",
                f"Todavía hay {missing} bloque(s) sin tiempo registrado.\n\n¿Deseas enviar el informe a Baruc de todas formas?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        fp = self._report_fingerprint()
        if self._send_report_to_baruc(is_auto=False):
            self._last_auto_report_fingerprint = fp

    def _send_report_to_baruc(self, is_auto: bool = False) -> bool:
        if self.baruc_report_thread and self.baruc_report_thread.isRunning():
            return False
        try:
            payload = build_timing_report_payload(
                self.assignments,
                is_weekend=self.is_weekend_session,
                is_auto_sent=is_auto,
                app_version=APP_VERSION,
            )
        except BarucError as e:
            if not is_auto:
                self._show_plain_message(QMessageBox.Icon.Warning, "Error al preparar informe", str(e))
            return False

        self.btn_send_baruc_report.setEnabled(False)
        self.btn_send_baruc_report.setText("⏳ Enviando informe...")
        self.sync_status_label.setText(
            "Enviando informe automático de tiempos a Baruc..."
            if is_auto
            else "Enviando informe de tiempos a Baruc..."
        )
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #666666;")

        self.baruc_report_thread = BarucReportThread(
            domain=self.baruc_domain,
            protected_token=self.baruc_timings_token_dpapi,
            payload=payload,
            is_auto=is_auto,
        )
        self.baruc_report_thread.finished_ok.connect(self._on_baruc_report_ok)
        self.baruc_report_thread.failed.connect(self._on_baruc_report_failed)
        self.baruc_report_thread.start()
        return True

    def _on_baruc_report_ok(self, res: dict, is_auto: bool):
        self.btn_send_baruc_report.setEnabled(True)
        self.btn_send_baruc_report.setText("📤 Enviar informe a Baruc")
        now_str = datetime.now().strftime("%H:%M:%S")
        raw_count = res.get("items_count") if isinstance(res, dict) else None
        raw_over = res.get("overtime_count") if isinstance(res, dict) else None
        try:
            count = int(raw_count) if raw_count is not None else len(self.assignments)
        except (ValueError, TypeError):
            count = len(self.assignments)
        try:
            over = int(raw_over) if raw_over is not None else 0
        except (ValueError, TypeError):
            over = 0
        tag = "automáticamente " if is_auto else ""
        self.sync_status_label.setText(
            f"✓ Informe enviado {tag}a Baruc ({count} partes · {over} excedidas · {now_str})."
        )
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #2E7D32;")
        if not is_auto:
            self._show_plain_message(
                QMessageBox.Icon.Information,
                "Informe enviado a Baruc",
                f"El informe de tiempos se ha guardado correctamente en el Área Ancianos de Baruc.\n\n"
                f"• Partes enviadas: {count}\n"
                f"• Partes que superaron el tiempo: {over}",
            )
        if self._pending_auto_resend:
            self._pending_auto_resend = False
            self._maybe_auto_send_report()

    def _on_baruc_report_failed(self, error_msg: str, is_auto: bool):
        self.btn_send_baruc_report.setEnabled(True)
        self.btn_send_baruc_report.setText("📤 Enviar informe a Baruc")
        # Permitir reintento posterior si falló el envío (manual o automático)
        self._last_auto_report_fingerprint = None
        self.sync_status_label.setText(f"Baruc (informe): {error_msg}")
        self.sync_status_label.setStyleSheet("font-size: 11px; color: #D9534F;")
        if not is_auto:
            self._show_plain_message(
                QMessageBox.Icon.Warning,
                "No se pudo enviar el informe a Baruc",
                f"Error al enviar los tiempos a Baruc:\n\n{error_msg}",
            )
        if self._pending_auto_resend:
            self._pending_auto_resend = False
            self._maybe_auto_send_report()

    def toggle(self):
        if self.is_running:
            self.is_running = False
            self.timer.stop()
            self.btn_toggle.setText("Iniciar")

            next_row = self.active_row_index + 1
            if 0 <= next_row < self.table.rowCount():
                self.table.selectRow(next_row)
                self.sync_timer_from_row(next_row)

            self._maybe_auto_send_report()

        else:
            row = self.table.currentRow()
            if row >= 0:
                self.active_row_index = row
                selected_task = self.assignments[self.active_row_index]
                self.total_duration = float(selected_task["duration_mins"] * 60)

                existing_elapsed = max(0.0, float(selected_task.get("actual_seconds", 0.0)))
                self.time_elapsed = existing_elapsed
                self.time_left = self.total_duration - existing_elapsed

                item = self.table.item(self.active_row_index, self._col_real())
                if item:
                    item.setText(self._format_actual_time(existing_elapsed))

                self.is_running = True
                self.btn_toggle.setText("Parar")
                self.last_update_time = time.monotonic()
                self.update_interfaces()
                self.timer.start(100)

    def run_clock_engine(self):
        if not self.is_running or self.active_row_index < 0 or self.active_row_index >= len(self.assignments):
            return

        current_time = time.monotonic()
        elapsed = max(0.0, current_time - self.last_update_time)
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

        item = self.table.item(self.active_row_index, self._col_real())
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
