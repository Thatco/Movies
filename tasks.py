"""
tasks.py

Running slow work (scans, imports, Plex sign-in) on a background thread so
windows stay responsive. Used by the main window (app.py) and the setup
window (setup_wizard.py).

It lives in its own module because app.py imports setup_wizard.py, so
setup_wizard.py can't import app.py back (Python would hit a circular
import: each module waiting for the other to finish loading).
"""

import threading

from PySide6.QtCore import QObject, QThread, Signal, Slot


class TaskWorker(QObject):
    """Runs one long task on a background thread so the window stays usable.

    The task is a function(progress, note, cancel_event) -> result:
      progress(done, total, message)  report how far along it is
      note(text)                      pass back a message for the user
      cancel_event                    a threading.Event; set when Cancel is clicked
    The signals below carry its updates back to the window safely.
    """

    progress = Signal(int, int, str)
    note = Signal(str)
    finished = Signal(object, object)  # (result, error): one of them is None

    def __init__(self, task):
        super().__init__()
        self.task = task
        self.cancel_event = threading.Event()

    @Slot()
    def run(self):
        try:
            result = self.task(self.progress.emit, self.note.emit, self.cancel_event)
            self.finished.emit(result, None)
        except Exception as error:  # reported in a message box, not a crash
            self.finished.emit(None, error)


class BackgroundTask(QObject):
    """One TaskWorker on its own QThread, cleaned up when it finishes.

    A small convenience for windows that don't need the main window's full
    status-bar machinery:

        self.job = BackgroundTask(self, task, on_finished, on_progress, on_note)
        ...
        self.job.cancel()            # asks the task to stop (if it checks)

    on_finished(result, error) runs on the window's thread once the task is
    done (exactly one of result / error is None).

    Why this is a QObject: Qt delivers a signal on the thread that owns
    the receiving object. A plain Python object owns no thread, so its
    method would run on the WORKER thread, where touching the window (or
    waiting for the thread itself) goes wrong. As a QObject created by the
    window, _finished runs on the window's thread.
    """

    def __init__(self, parent, task, on_finished, on_progress=None, on_note=None):
        super().__init__(parent)
        self._on_finished = on_finished
        self.running = True
        self.thread = QThread(parent)
        self.worker = TaskWorker(task)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        if on_progress:
            self.worker.progress.connect(on_progress)
        if on_note:
            self.worker.note.connect(on_note)
        self.worker.finished.connect(self._finished)
        self.thread.start()

    def cancel(self):
        self.worker.cancel_event.set()

    def wait(self):
        """Block until the thread has stopped (used when a window closes)."""
        self.thread.quit()
        self.thread.wait()

    @Slot(object, object)
    def _finished(self, result, error):
        self.running = False
        self.thread.quit()
        self.thread.wait()
        self.thread.deleteLater()
        self.worker.deleteLater()
        self._on_finished(result, error)
