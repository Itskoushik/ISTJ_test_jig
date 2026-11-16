"""PyInstaller entry point: install diagnostics before loading the GUI stack."""
import sys

from core.bootstrap_logging import install_startup_logging
install_startup_logging()

import main3

sys.exit(main3.run_application())