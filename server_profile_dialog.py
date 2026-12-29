"""Guarded Save-on-Enter behavior shared by both server configuration dialogs."""
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtWidgets import QDialog, QLabel


class ServerProfileDialog(QDialog):
    """Validate and persist before accepting; keep the form open on failure.

    Return/Enter is handled once at the dialog's input boundary instead of
    being forwarded to a default button. Qt can then activate Save as the
    default button for mouse/focus semantics without also delivering the same
    key to a second submission path.
    """

    def __init__(self, parent, title, stylesheet, handler):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setStyleSheet(stylesheet)
        self._handler = handler
        self._fields = {}
        self._save_box = None
        self._submitting = False
        self._saved = False
        self.saved_data = None
        self.error_label = QLabel()
        self.error_label.setObjectName("dialogError")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setWordWrap(True)
        self.error_label.hide()

    @property
    def fields(self):
        return self._fields

    @property
    def save_box(self):
        return self._save_box

    def bind(self, fields, save_box, save_button, cancel_button):
        """Attach controls after the caller has placed them in its layout."""
        self._fields = dict(fields)
        self._save_box = save_box
        self.save_button = save_button
        self.cancel_button = cancel_button
        save_button.setDefault(True)
        save_button.setAutoDefault(True)
        cancel_button.setDefault(False)
        cancel_button.setAutoDefault(False)
        for widget in (self, *self._fields.values(), save_box,
                       save_button, cancel_button):
            widget.installEventFilter(self)

    def raw_profile(self):
        return {
            key: edit.text() if key == "password" else edit.text().strip()
            for key, edit in self._fields.items()
        }

    def show_error(self, message):
        self.error_label.setText(str(message or "无法保存服务器配置"))
        self.error_label.show()

    def submit(self):
        """Run one save attempt; repeated or re-entrant calls are harmless."""
        if self._submitting or self._saved:
            return False
        self._submitting = True
        self.error_label.clear()
        self.error_label.hide()
        succeeded = False
        data = None
        try:
            data = self._handler(self.raw_profile(), self._save_box.isChecked())
        except ValueError as exc:
            self.show_error(exc)
        except Exception as exc:
            self.show_error("保存服务器配置失败：%s" % exc)
        else:
            succeeded = True
        finally:
            self._submitting = False
        if succeeded:
            self._saved = True
            self.saved_data = data
            self.accept()
            return True
        return False

    @property
    def saved(self):
        return self._saved

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            key = event.key()
            blocked_modifiers = (Qt.KeyboardModifier.ControlModifier |
                                 Qt.KeyboardModifier.AltModifier |
                                 Qt.KeyboardModifier.MetaModifier)
            plain_return = (key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and
                            not (event.modifiers() & blocked_modifiers))
            if plain_return:
                event.accept()
                if (event.type() == QEvent.Type.KeyPress and
                        not event.isAutoRepeat()):
                    self.submit()
                return True
        return super().eventFilter(watched, event)
