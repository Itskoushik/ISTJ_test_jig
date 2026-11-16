"""Small adapter that routes screen changes through HALApplication when present."""

from PyQt5.QtWidgets import QApplication


def is_live_widget(widget) -> bool:
    """Return False for empty or already-deleted Qt wrappers."""
    if widget is None:
        return False
    try:
        widget.objectName()
    except RuntimeError:
        return False
    except AttributeError:
        return False
    return True


def navigate_screen(source, destination) -> bool:
    """Transition between top-level screens without closing retained parents."""
    if not is_live_widget(destination):
        return False
    app = QApplication.instance()
    if app is not None and getattr(app, "_application_exit_requested", False):
        return False
    navigator = getattr(app, "_navigate_screen", None) if app is not None else None
    if callable(navigator):
        return bool(navigator(source, destination))

    try:
        destination.show()
        destination.raise_()
        destination.activateWindow()
        if is_live_widget(source) and source is not destination:
            source.hide()
        return True
    except Exception:
        if destination is not source:
            try:
                destination.hide()
            except Exception:
                pass
        if is_live_widget(source):
            try:
                source.show()
                source.raise_()
                source.activateWindow()
            except Exception:
                pass
        return False
