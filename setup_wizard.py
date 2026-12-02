"""
setup_wizard.py

The setup window: everything a fresh install needs, one page at a time.

    1. Welcome     what you'll need
    2. Everything  find es.exe and check that Everything is running
    3. Letterboxd  choose your export (.zip)
    4. Plex        optional: sign in (PIN sign-in, see plex_auth.py) and
                   tick your friends' servers
    5. Finish      save config.json, then import, scan and check Plex,
                   with progress shown here

It opens by itself when config.json or movies.db is missing (see app.main),
and File > Setup reopens it with your current settings filled in, e.g. to
sign in to Plex again. Nothing is saved until the last page's button is
clicked, so cancelling partway leaves everything as it was.

Drives and folders to exclude aren't set up here: the scan covers every
drive Everything indexes, and the sidebar's checkboxes (made from what the
scan finds) and "Folders to exclude" already handle choosing among them.

Built on Qt's QWizard, which supplies the Back / Next / Finish buttons and
asks each page "may the user continue?" through isComplete().
"""

import webbrowser
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWizard,
    QWizardPage,
)

import config
import everything_search
import plex_auth
from tasks import BackgroundTask

LETTERBOXD_EXPORT_PAGE = "https://letterboxd.com/settings/data/"
EXPORT_FILTER = "Letterboxd export (*.zip ratings.csv);;All files (*)"


def _label(text):
    """A wrapping label whose links open in the browser."""
    label = QLabel(text)
    label.setWordWrap(True)
    label.setOpenExternalLinks(True)
    label.setTextInteractionFlags(Qt.TextBrowserInteraction)
    return label


def ask_library_choices(parent, choices):
    """Ask which movie library to use on each server that has several.

    `choices` is a list of plex_remote.LibraryChoiceNeeded. Each answer is
    saved (library_defaults.json), so it's only ever asked once. Returns
    how many were answered. Used by the setup window and Refresh Plex.
    """
    import plex_remote  # needs `requests`; only loaded when Plex is in use

    answered = 0
    for needed in choices:
        names = [title for _key, title in needed.libraries]
        name, ok = QInputDialog.getItem(
            parent, "Choose a movie library",
            f"'{needed.server_name}' has several movie libraries.\n"
            "Which one should MovieSearch check? (Remembered from now on.)",
            names, 0, False,
        )
        if ok:
            key = needed.libraries[names.index(name)][0]
            plex_remote.save_library_choice(needed.server_name, key)
            answered += 1
    return answered


# ----------------------------------------------------------------------
# Pages
# ----------------------------------------------------------------------
class WelcomePage(QWizardPage):
    def __init__(self, first_run):
        super().__init__()
        self.setTitle("Welcome to MovieSearch" if first_run else "MovieSearch setup")
        layout = QVBoxLayout(self)
        if first_run:
            intro = (
                "MovieSearch matches your Letterboxd films to the movie files on your "
                "drives (and, optionally, on friends' Plex servers). A few steps get it "
                "ready:"
            )
        else:
            intro = (
                "Your current settings are filled in. Change what you need; nothing is "
                "saved until you click the button on the last page."
            )
        layout.addWidget(_label(intro))
        layout.addWidget(_label(
            "<ul>"
            "<li><b>Everything</b> (voidtools) installed and running, plus its "
            "command-line tool <b>es.exe</b>: MovieSearch uses it to find files "
            "instantly.</li>"
            "<li>Your <b>Letterboxd export</b>: the .zip from "
            f"<a href='{LETTERBOXD_EXPORT_PAGE}'>Letterboxd's Settings &gt; Data</a> "
            "(\"Export your data\").</li>"
            "<li><i>Optional:</i> a <b>Plex</b> account, to see which films your "
            "friends' Plex servers have.</li>"
            "</ul>"
        ))
        layout.addStretch()


class EverythingPage(QWizardPage):
    """Find es.exe and test it. Next stays disabled until a test passes."""

    def __init__(self):
        super().__init__()
        self.setTitle("Everything")
        self.setSubTitle("MovieSearch searches your drives through Everything's es.exe.")
        self.passed_path = None  # the path that last passed the test

        self.path_box = QLineEdit()
        self.path_box.setPlaceholderText(r"...\Everything\es.exe")
        self.path_box.textChanged.connect(self._path_changed)
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        test = QPushButton("Test")
        test.clicked.connect(self.run_test)
        row = QHBoxLayout()
        row.addWidget(self.path_box, 1)
        row.addWidget(browse)
        row.addWidget(test)

        self.status = _label("")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Location of es.exe:"))
        layout.addLayout(row)
        layout.addWidget(self.status)
        layout.addWidget(_label(
            "es.exe is a separate small download from voidtools: "
            f"<a href='{everything_search.ES_DOWNLOAD_URL}'>Everything command-line "
            "interface</a>. Unzip it into Everything's folder (or anywhere) and point "
            "to it here."
        ))
        layout.addStretch()

    def initializePage(self):
        # Fill in the first es.exe found (the saved one comes first) and
        # test it straight away, so usually this page is just "Next".
        if not self.path_box.text():
            found = everything_search.find_es_candidates()
            if found:
                self.path_box.setText(str(found[0]))
        if self.path_box.text():
            self.run_test()
        else:
            self.status.setText("es.exe wasn't found in the usual places. Use Browse...")

    def _browse(self):
        chosen, _ = QFileDialog.getOpenFileName(
            self, "Find es.exe", self.path_box.text() or "", "es.exe (es.exe);;Programs (*.exe)"
        )
        if chosen:
            self.path_box.setText(str(Path(chosen)))
            self.run_test()

    def _path_changed(self):
        self.passed_path = None  # a different path has to be tested again
        self.completeChanged.emit()

    def run_test(self):
        path = self.path_box.text().strip().strip('"')
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            ok, message = everything_search.check_es(path)
        finally:
            QApplication.restoreOverrideCursor()
        self.status.setText(("✔ " if ok else "✖ ") + message)
        self.passed_path = path if ok else None
        self.completeChanged.emit()

    def isComplete(self):
        return self.passed_path is not None


class LetterboxdPage(QWizardPage):
    """Choose the export. Required on a fresh install, optional afterwards."""

    def __init__(self):
        super().__init__()
        self.setTitle("Letterboxd")
        self.setSubTitle("Your film list comes from a Letterboxd export.")
        self.export_path = None

        choose = QPushButton("Choose export...")
        choose.clicked.connect(self._choose)
        self.chosen_label = _label("")
        self.note = _label("")
        layout = QVBoxLayout(self)
        layout.addWidget(_label(
            f"On Letterboxd, open <a href='{LETTERBOXD_EXPORT_PAGE}'>Settings &gt; Data</a> "
            "and click <b>Export your data</b>. Then choose the downloaded .zip here "
            "(no need to unzip it). An unzipped export works too: pick its ratings.csv."
        ))
        row = QHBoxLayout()
        row.addWidget(choose)
        row.addWidget(self.chosen_label, 1)
        layout.addLayout(row)
        layout.addWidget(self.note)
        layout.addStretch()

    def initializePage(self):
        if config.DB_PATH.exists() and self.export_path is None:
            self.note.setText(
                "Your library is already loaded, so this step is optional. Choose a "
                "newer export only if you want to update it (File > Import Letterboxd "
                "Data does the same later)."
            )

    def _choose(self):
        import movie_list_export

        chosen, _ = QFileDialog.getOpenFileName(
            self, "Choose your Letterboxd export", str(Path.home() / "Downloads"), EXPORT_FILTER
        )
        if not chosen:
            return
        try:
            movie_list_export.check_export(chosen)
        except movie_list_export.BadExportError as error:
            QMessageBox.warning(self, "Not a Letterboxd export", str(error))
            return
        self.export_path = chosen
        self.chosen_label.setText("✔ " + Path(chosen).name)
        self.completeChanged.emit()

    def isComplete(self):
        return self.export_path is not None or config.DB_PATH.exists()


class PlexPage(QWizardPage):
    """Optional: sign in to Plex and tick the servers to check."""

    def __init__(self, saved):
        super().__init__()
        self.setTitle("Plex (optional)")
        self.setSubTitle("See which of your films are on friends' Plex servers. "
                         "Click Next to skip.")
        self.client_id = saved.get("plex_client_identifier") or plex_auth.new_client_identifier()
        self.token = saved.get("plex_account_token") or None
        self.saved_servers = list(saved.get("friend_server_names") or [])
        self.job = None
        self._checked_saved = False

        self.sign_in_button = QPushButton("Sign in with Plex")
        self.sign_in_button.clicked.connect(self._sign_in)
        self.cancel_button = QPushButton("Cancel sign-in")
        self.cancel_button.clicked.connect(self._cancel)
        self.cancel_button.hide()
        row = QHBoxLayout()
        row.addWidget(self.sign_in_button)
        row.addWidget(self.cancel_button)
        row.addStretch()

        self.status = _label("")
        self.link = _label("")
        self.servers_label = QLabel("Servers to check (friends' servers are ticked):")
        self.servers = QListWidget()
        self.servers_label.hide()
        self.servers.hide()

        layout = QVBoxLayout(self)
        layout.addWidget(_label(
            "<b>Sign in with Plex</b> opens Plex's own sign-in page in your browser. "
            "Your password goes only to Plex; MovieSearch receives a sign-in token, "
            "saved in config.json on this computer. It appears in your Plex account "
            "under <i>Authorized Devices</i> as \"MovieSearch\", where you can remove "
            "it at any time."
        ))
        layout.addLayout(row)
        layout.addWidget(self.status)
        layout.addWidget(self.link)
        layout.addWidget(self.servers_label)
        layout.addWidget(self.servers, 1)

    # --- checking a saved sign-in ------------------------------------
    def initializePage(self):
        if self.token and not self._checked_saved:
            self._checked_saved = True
            self.status.setText("Checking your saved Plex sign-in...")
            token, client_id = self.token, self.client_id

            def task(_progress, _note, _cancel):
                check = plex_auth.check_token(token, client_id)
                servers = plex_auth.list_servers(token, client_id) if check.state == "valid" else []
                return check, servers

            self._run(task, self._saved_checked)

    def _saved_checked(self, result, error):
        if error is not None:
            self.status.setText(f"Couldn't check the saved sign-in: {error}")
            self._show_servers([plex_auth.Server(n, False) for n in self.saved_servers])
            return
        check, servers = result
        if check.state == "valid":
            self.status.setText(f"✔ Signed in as {check.username}.")
            self.sign_in_button.setText("Sign in again")
            self._show_servers(servers)
        elif check.state == "invalid":
            self.token = None
            self.status.setText(f"✖ {check.detail} Click Sign in with Plex.")
        else:
            # Can't tell (plex.tv unreachable...): keep the token and the
            # saved server names; nothing is lost by carrying on.
            self.status.setText(f"{check.detail} Your saved sign-in is kept.")
            self._show_servers([plex_auth.Server(n, False) for n in self.saved_servers])

    # --- signing in ----------------------------------------------------
    def _sign_in(self):
        self.status.setText("Opening Plex's sign-in page in your browser...")
        client_id = self.client_id

        def task(_progress, note, cancel):
            # `note` carries the sign-in address back to this window.
            token = plex_auth.sign_in(client_id, note, cancel)
            if not token:
                return None
            return token, plex_auth.check_token(token, client_id), plex_auth.list_servers(token, client_id)

        self._run(task, self._signed_in, on_note=self._open_sign_in_page)
        self.cancel_button.show()

    def _open_sign_in_page(self, url):
        webbrowser.open(url)
        self.status.setText("Waiting for you to approve MovieSearch in the browser...")
        self.link.setText(f"No browser window? <a href='{url}'>Open Plex's sign-in page</a>.")

    def _cancel(self):
        if self.job is not None:
            self.job.cancel()
            self.status.setText("Cancelling...")

    def _signed_in(self, result, error):
        self.cancel_button.hide()
        self.link.setText("")
        if error is not None:
            self.status.setText(f"✖ Sign-in failed: {error}")
            return
        if result is None:
            self.status.setText("Sign-in cancelled (or it timed out). You can try again or skip Plex.")
            return
        self.token, check, servers = result
        self.status.setText(f"✔ Signed in as {check.username or 'your Plex account'}.")
        self.sign_in_button.setText("Sign in again")
        self._show_servers(servers)

    # --- the server list -----------------------------------------------
    def _show_servers(self, servers):
        self.servers.clear()
        for server in servers:
            if server.owned:
                text = f"{server.name}   (your own server)"
            elif server.owner:
                text = f"{server.name}   (shared by {server.owner})"
            else:
                text = server.name
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, server.name)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            # Saved choices win; otherwise tick every friend's server.
            ticked = (server.name in self.saved_servers) if self.saved_servers else not server.owned
            item.setCheckState(Qt.Checked if ticked else Qt.Unchecked)
            self.servers.addItem(item)
        has_servers = bool(servers)
        self.servers_label.setVisible(has_servers)
        self.servers.setVisible(has_servers)
        if not has_servers and self.token:
            self.status.setText(self.status.text() + " No Plex servers are shared with this account.")

    def chosen_servers(self):
        return [
            self.servers.item(i).data(Qt.UserRole)
            for i in range(self.servers.count())
            if self.servers.item(i).checkState() == Qt.Checked
        ]

    # --- plumbing --------------------------------------------------------
    def _run(self, task, on_finished, on_note=None):
        def finished(result, error):
            self.job = None
            self.sign_in_button.setEnabled(True)
            self.completeChanged.emit()
            on_finished(result, error)

        self.sign_in_button.setEnabled(False)
        self.job = BackgroundTask(self, task, finished, on_note=on_note)
        self.completeChanged.emit()

    def isComplete(self):
        return self.job is None  # not while signing in / checking

    def stop(self):
        """The window is closing: stop any sign-in and wait for it."""
        if self.job is not None:
            self.job.cancel()
            self.job.wait()


class FinishPage(QWizardPage):
    """Save the settings, then run the chosen steps with progress shown."""

    def __init__(self):
        super().__init__()
        self.setTitle("Save and start")
        self.job = None
        self.done = False
        self.saved_settings = False  # set once config.json has been written

        self.import_box = QCheckBox("Load the Letterboxd export")
        self.scan_box = QCheckBox("Search your drives for every film (about a minute)")
        self.plex_box = QCheckBox("Check the chosen Plex servers")
        self.start_button = QPushButton("Save settings and start")
        self.start_button.clicked.connect(self._start)
        self.progress = QProgressBar()
        self.progress.hide()
        self.log = _label("")

        layout = QVBoxLayout(self)
        layout.addWidget(_label(
            "The button saves your settings to config.json and runs the ticked steps. "
            "(Finish also saves the settings, without running anything.)"
        ))
        for box in (self.import_box, self.scan_box, self.plex_box):
            layout.addWidget(box)
        row = QHBoxLayout()
        row.addWidget(self.start_button)
        row.addStretch()
        layout.addLayout(row)
        layout.addWidget(self.progress)
        layout.addWidget(self.log)
        layout.addStretch()

    def initializePage(self):
        wizard = self.wizard()
        has_export = wizard.letterboxd.export_path is not None
        saved = wizard.saved
        has_plex = bool(wizard.plex.token and wizard.plex.chosen_servers())
        es_changed = wizard.everything.passed_path != saved.get("es_path")
        plex_changed = (wizard.plex.token != saved.get("plex_account_token")
                        or wizard.plex.chosen_servers() != saved.get("friend_server_names"))
        first_time = not config.DB_PATH.exists()

        self.import_box.setEnabled(has_export)
        self.import_box.setChecked(has_export)
        # A scan is worth it on a fresh install, after a new export, or
        # when es.exe changed; otherwise R / Rescan Drives cover it.
        self.scan_box.setChecked(first_time or has_export or es_changed)
        self.plex_box.setEnabled(has_plex)
        # Likewise Plex: checked when it's new or changed (Refresh Plex
        # in the main window does it any other time).
        self.plex_box.setChecked(has_plex and (first_time or plex_changed))

    def _settings(self):
        wizard = self.wizard()
        changes = {"es_path": wizard.everything.passed_path}
        plex = wizard.plex
        if plex.token:
            changes.update({
                "plex_account_token": plex.token,
                "plex_client_identifier": plex.client_id,
                "friend_server_names": plex.chosen_servers(),
            })
        return changes

    def _save(self):
        config.save_config(self._settings())
        self.saved_settings = True

    def validatePage(self):
        """Finish clicked. Save the settings even if the button above
        wasn't used, so changes (e.g. new Plex servers) are never lost."""
        if not self.saved_settings:
            self._save()
        return True

    def _start(self):
        wizard = self.wizard()
        self._save()
        everything_search.forget_es_path()  # use the es.exe just saved

        do_import = self.import_box.isChecked()
        do_scan = self.scan_box.isChecked()
        do_plex = self.plex_box.isChecked()
        export_path = wizard.letterboxd.export_path

        def task(progress, note, cancel):
            # Imported here: these pull in the whole data pipeline, which
            # the window itself doesn't need until this button is clicked.
            import database
            import links
            import movie_list_export
            import scanner

            summary = {}
            if do_import:
                progress(0, 3, "Loading the Letterboxd export")
                summary["backup"] = database.backup_database("before-import")
                folder = movie_list_export.import_export(export_path)
                lines = []
                movie_list_export.write_movie_list(
                    movie_list_export.build_movie_list(folder, log=lines.append)
                )
                summary["import"] = database.load_movie_list()
            links.ensure_database(config.DB_PATH)  # the confirmation tables
            if do_scan:
                summary["scan_seconds"] = scanner.run_scan(progress=progress, cancel_event=cancel)
            if do_plex:
                import remote_scanner

                progress(0, 1, "Checking Plex servers")
                summary["plex"] = remote_scanner.run_remote_refresh(
                    progress=progress, log=note, interactive=False
                )
            return summary

        self.start_button.setEnabled(False)
        for box in (self.import_box, self.scan_box, self.plex_box):
            box.setEnabled(False)
        self.progress.show()
        self.progress.setRange(0, 0)  # "busy" until real numbers arrive
        self.notes = []
        self.log.setText("Settings saved.")
        self.job = BackgroundTask(self, task, self._finished, self._on_progress, self.notes.append)
        self.completeChanged.emit()

    def _on_progress(self, done, total, message):
        self.progress.setRange(0, max(total, 1))
        self.progress.setValue(done)
        self.log.setText(f"{message}: {done} of {total}")

    def _finished(self, result, error):
        import scanner

        self.job = None
        self.progress.hide()
        if isinstance(error, scanner.ScanCancelled):
            self.log.setText("Cancelled. Your settings are saved; rescan any time with Rescan Drives.")
        elif error is not None:
            self.log.setText(
                f"✖ Something went wrong: {error}\n\nYour settings are saved. You can "
                "click the button again, or finish and use the Library menu later."
            )
            self.start_button.setEnabled(True)
        else:
            self.log.setText(self._describe(result))
            self.done = True
            choices = (result.get("plex") or {}).get("library_choices")
            if choices and ask_library_choices(self, choices):
                self.log.setText(self.log.text() + "\n\nLibrary choice saved: click "
                                 "Refresh Plex in the main window to check those servers.")
        self.completeChanged.emit()

    def _describe(self, result):
        lines = ["✔ All done."]
        if "import" in result:
            imported = result["import"]
            lines.append(f"Letterboxd: {imported['movies']} films in your library "
                         f"({len(imported['new_ids'])} new).")
        if "scan_seconds" in result:
            lines.append(f"Drives searched in {result['scan_seconds']:.0f} seconds.")
        if "plex" in result:
            plex = result["plex"]
            lines.append(f"Plex: {plex['matches']} films found on {plex['servers']} server(s).")
        lines.extend(self.notes)
        lines.append("Click Finish to open MovieSearch.")
        return "\n".join(lines)

    def isComplete(self):
        # Finish needs a library to open: either it already existed or the
        # run above just made it. Never while the run is going.
        return self.job is None and (self.done or config.DB_PATH.exists())

    def stop(self):
        if self.job is not None:
            self.job.cancel()
            self.job.wait()


class SetupWizard(QWizard):
    """The setup window. exec() returns QDialog.Accepted after Finish."""

    def __init__(self, parent=None, first_run=True):
        super().__init__(parent)
        self.setWindowTitle("MovieSearch setup")
        self.setMinimumSize(640, 500)
        self.setOption(QWizard.NoBackButtonOnLastPage, True)
        self.saved = config.load_config()

        self.everything = EverythingPage()
        self.letterboxd = LetterboxdPage()
        self.plex = PlexPage(self.saved)
        self.finish = FinishPage()
        if self.saved.get("es_path"):
            self.everything.path_box.setText(self.saved["es_path"])
        for page in (WelcomePage(first_run), self.everything, self.letterboxd,
                     self.plex, self.finish):
            self.addPage(page)

    def reject(self):
        """Cancel / Esc / the X button: stop any background work first, so
        no thread is left running against a closed window."""
        for page in (self.plex, self.finish):
            page.stop()
        super().reject()
