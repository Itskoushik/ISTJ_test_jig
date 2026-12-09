"""Single-action dialog shown when startup prechecks cannot ready a device."""

from PyQt5.QtCore import pyqtSignal
from PyQt5.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout


class DeviceInitializationFailureDialog(QDialog):
    """Keep the precheck failure choice explicit: return to connections."""

    return_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Device Could Not Be Initialized")
        self.setModal(True)
        self.setMinimumWidth(420)
        self.setStyleSheet("""
            QDialog { background: #f7f9fc; }
            QLabel#failureHeading { color: #172b4d; font-size: 18px; font-weight: 600; }
            QLabel#failureMessage { color: #42526e; font-size: 13px; }
            QLabel#failedDevices { color: #b42318; font-size: 13px; font-weight: 600;
                                   background: #fff1f0; border: 1px solid #fecdca;
                                   border-radius: 5px; padding: 10px; }
            QPushButton { background: #1f6feb; color: white; border: 0; border-radius: 5px;
                          padding: 10px 16px; font-weight: 600; }
            QPushButton:hover { background: #185abc; }
            QPushButton:disabled { background: #8aa9d6; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(16)
        heading = QLabel("Device initialization failed")
        heading.setObjectName("failureHeading")
        layout.addWidget(heading)
        self.message_label = QLabel("The following device(s) could not be initialized during the precheck:")
        self.message_label.setObjectName("failureMessage")
        self.message_label.setWordWrap(True)
        layout.addWidget(self.message_label)
        self.failed_devices_label = QLabel("Device not identified")
        self.failed_devices_label.setObjectName("failedDevices")
        self.failed_devices_label.setWordWrap(True)
        layout.addWidget(self.failed_devices_label)
        detail = QLabel("Check the connections, then start the test again.")
        detail.setObjectName("failureMessage")
        layout.addWidget(detail)
        self.return_button = QPushButton("Return to Connection Screen", self)
        layout.addWidget(self.return_button)
        self.return_button.clicked.connect(self.request_return)
        self._cleanup_active = False

    def request_return(self):
        if not self._cleanup_active:
            self.return_requested.emit()

    def set_cleanup_active(self, active):
        self._cleanup_active = bool(active)
        self.return_button.setEnabled(not active)

    def closeEvent(self, event):
        # The window X follows the same cleanup and navigation path as the
        # explicit button. Keep the modal visible while cleanup is in flight.
        event.ignore()
        self.request_return()

    def reject(self):
        # Escape is treated like the window close action as well.
        self.request_return()
