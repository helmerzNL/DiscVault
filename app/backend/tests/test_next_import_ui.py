import os
import re
import unittest


NEXT_VIEWS_UI_PATH = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__),
        "..",
        "next_views_ui.py",
    )
)


class MigrationReviewCountsTests(unittest.TestCase):
    """The first-run review screen must be able to show a file import's counts."""

    @classmethod
    def setUpClass(cls):
        backend = os.path.dirname(NEXT_VIEWS_UI_PATH)
        with open(os.path.join(backend, "next_views_migration.py"), encoding="utf-8") as handle:
            cls.page = handle.read()
        with open(os.path.join(backend, "next_common.py"), encoding="utf-8") as handle:
            cls.worker = handle.read()
        with open(NEXT_VIEWS_UI_PATH, encoding="utf-8") as handle:
            cls.wizard = handle.read()

    def test_box_set_tile_reads_the_counts_a_file_import_reports(self):
        # It read `box_sets` only, the legacy database's name, so every file
        # import showed zero box sets (helmerzNL/DiscVault#1048).
        self.assertIn("counts.box_sets || counts.namedBoxSets || counts.boxSets", self.page)

    def test_rows_left_out_are_listed_under_the_tiles(self):
        self.assertIn('id="migrationFlowNotes"', self.page)
        self.assertIn("renderMigrationFlowNotes(counts);", self.page)
        for count, key in (
            ("wishlist", "importWizard.noteWishlist"),
            ("rowsWithoutTitle", "importWizard.noteNoTitle"),
            ("duplicateRows", "importWizard.noteDuplicates"),
            ("barcodesDropped", "importWizard.noteBarcodes"),
        ):
            self.assertIn(f'add(counts.{count}, "{key}"', self.page)
        self.assertIn('"importWizard.noteLimit"', self.page)

    def test_row_limit_is_the_writers(self):
        limits = {
            re.search(r"^IMPORT_ROW_LIMIT = (\d+)$", self.worker, re.M).group(1),
            re.search(r"const IMPORT_WIZARD_ROW_LIMIT = (\d+);", self.wizard).group(1),
            re.search(r"const MIGRATION_FILE_ROW_LIMIT = (\d+);", self.page).group(1),
        }
        self.assertEqual(len(limits), 1, limits)


class ImportRowReasonTextTests(unittest.TestCase):
    """The page script is a Python string, so a `\\"` written in it reaches the browser as a bare quote."""

    def test_the_quoted_title_does_not_end_the_script_string(self):
        import ast

        with open(NEXT_VIEWS_UI_PATH, encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        emitted = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "rowReasonIdRenamed" in node.value
        ]
        self.assertTrue(emitted)
        for script in emitted:
            # As the browser gets it: the fallback text is one string literal.
            self.assertIn('"Taken as “{other}” in your library under a new title', script)
            self.assertIn('"Has the id of “{other}” in your library but is another title', script)
            self.assertIn('data-import-wizard-row-report${rowReport.some(', script)


class NextImportCenterUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(NEXT_VIEWS_UI_PATH, encoding="utf-8") as handle:
            cls.source = handle.read()
        start = cls.source.index('<section class="import-view hidden" id="importView"')
        end = cls.source.index('<section class="discover-view hidden" id="discoverView">')
        cls.markup = cls.source[start:end]

    def test_mode_tabs_use_dashboard_tablist(self):
        self.assertIn(
            'class="detail-submenu profile-dashboard-tabs import-section-tabs import-mode-tabs" role="tablist"',
            self.markup,
        )
        expected = (
            ("add", "importTabAdd", "importPanelAdd", "true"),
            ("sources", "importTabSources", "importPanelSources", "false"),
            ("jobs", "importTabJobs", "importPanelJobs", "false"),
        )
        for tab, tab_id, panel_id, selected in expected:
            self.assertIn(f'id="{tab_id}"', self.markup)
            self.assertIn(f'aria-controls="{panel_id}"', self.markup)
            self.assertIn(f'data-import-tab="{tab}"', self.markup)
            self.assertIn(f'id="{panel_id}"', self.markup)
            self.assertIn(f'data-import-panel="{tab}"', self.markup)
            button = re.search(
                rf'<button[^>]*id="{tab_id}"[^>]*>',
                self.markup,
            )
            self.assertIsNotNone(button, tab_id)
            self.assertIn('role="tab"', button.group(0))
            self.assertIn(f'aria-selected="{selected}"', button.group(0))

    def test_method_tabs_use_dashboard_tablist(self):
        self.assertIn(
            'class="detail-submenu profile-dashboard-tabs import-section-tabs import-method-tabs" role="tablist"',
            self.markup,
        )
        expected = (
            ("camera", "importMethodTabCamera", "importMethodPanelCamera"),
            ("single", "importMethodTabSingle", "importMethodPanelSingle"),
            ("batch", "importMethodTabBatch", "importMethodPanelBatch"),
            ("boxset", "importMethodTabBoxset", "importMethodPanelBoxset"),
        )
        for method, tab_id, panel_id in expected:
            self.assertIn(f'id="{tab_id}"', self.markup)
            self.assertIn(f'aria-controls="{panel_id}"', self.markup)
            self.assertIn(f'data-import-method="{method}"', self.markup)
            self.assertIn(f'data-import-method-panel="{method}"', self.markup)

    def test_every_panel_uses_the_dashboard_shell(self):
        panels = re.findall(r'data-import-panel="([a-z]+)"', self.markup)
        self.assertEqual(sorted(panels), ["add", "jobs", "sources"])
        self.assertEqual(
            self.markup.count('class="profile-dashboard import-dashboard"'),
            len(panels),
        )
        self.assertEqual(
            self.markup.count('class="profile-dashboard-intro"'),
            len(panels),
        )
        for panel in panels:
            self.assertIn(f'role="tabpanel"', self.markup)
            self.assertIn(f'aria-labelledby="importTab{panel.capitalize()}"', self.markup)

    def test_import_cards_use_dashboard_card_classes(self):
        self.assertIn("profile-dashboard-card primary import-dashboard-card", self.markup)
        self.assertIn("profile-dashboard-card-head", self.markup)
        self.assertIn("profile-dashboard-card-icon", self.markup)
        for legacy in (
            "barcode-scanner-shell",
            "import-manual-card",
            "import-batch-card",
            "import-file-upload-card",
            "import-mapping-card",
            "import-scanner-card",
        ):
            self.assertNotIn(legacy, self.source, legacy)

    def test_functional_element_ids_are_preserved(self):
        for element_id in (
            "importScannerStartButton",
            "importScannerStopButton",
            "importFileUploadCard",
            "importCenterMappingCard",
            "importCenterJobs",
            "boxSetBuilderIdentifyCard",
            "boxSetBuilderActiveCard",
            "importCenterSources",
            "importCenterReview",
            "importWizardNextButton",
            "importWizardBackButton",
        ):
            self.assertIn(f'id="{element_id}"', self.markup, element_id)

    def test_tab_renderers_sync_aria_state(self):
        self.assertIn('button.setAttribute("aria-selected", selected ? "true" : "false");', self.source)
        self.assertIn('panel.setAttribute("aria-hidden", selected ? "false" : "true");', self.source)

    def test_import_dashboard_styles_exist(self):
        for rule in (
            ".import-dashboard {",
            ".import-dashboard-grid {",
            ".import-mode-tabs.profile-dashboard-tabs {",
            ".import-method-tabs.profile-dashboard-tabs {",
            ".import-section-tabs button[aria-selected=\"true\"]",
        ):
            self.assertIn(rule, self.source, rule)


class NextImportWizardUiTests(unittest.TestCase):
    """The collection import wizard: one place to import a file, in four steps.

    Static checks on the page source. They hold the parts a refactor removes
    without anything failing: the file import living in one tab only, the drop
    zone keeping a real file input, and a single path for picker and drop.
    """

    @classmethod
    def setUpClass(cls):
        with open(NEXT_VIEWS_UI_PATH, encoding="utf-8") as handle:
            cls.source = handle.read()
        start = cls.source.index('<section class="import-view hidden" id="importView"')
        end = cls.source.index('<section class="discover-view hidden" id="discoverView">')
        cls.markup = cls.source[start:end]
        panel_start = cls.markup.index('id="importPanelSources"')
        panel_end = cls.markup.index('id="importPanelJobs"')
        cls.wizard = cls.markup[panel_start:panel_end]

    def test_the_file_import_lives_in_the_wizard_only(self):
        self.assertEqual(self.markup.count('type="file"'), 3)  # two photo inputs + the wizard's
        self.assertEqual(self.wizard.count('id="importFileInput"'), 1)
        self.assertNotIn("importMethodTabCsv", self.source)
        self.assertNotIn("importMethodPanelCsv", self.source)

    def test_the_four_steps_are_in_order(self):
        steps = re.findall(r'data-import-wizard-step="([a-z]+)"', self.wizard)
        self.assertEqual(steps, ["source", "file", "check", "result"])
        markers = re.findall(r'data-import-wizard-marker="([a-z]+)"', self.wizard)
        self.assertEqual(markers, steps)
        self.assertIn('const IMPORT_WIZARD_STEPS = ["source", "file", "check", "result"];', self.source)

    def test_the_four_apps_are_offered_by_name(self):
        for plugin_id in ("import_clz_movies", "import_mymovies_dk", "import_bluray_com", "import_icollect"):
            self.assertIn(f'{{id: "{plugin_id}"', self.source, plugin_id)

    def test_the_drop_zone_is_a_label_around_a_real_file_input(self):
        zone = re.search(r'<label class="import-drop-zone" id="importDropZone" for="importFileInput">(.*?)</label>', self.wizard, re.S)
        self.assertIsNotNone(zone)
        file_input = re.search(r'<input[^>]*id="importFileInput"[^>]*>', zone.group(1))
        self.assertIsNotNone(file_input)
        # Hidden from sight, not from the keyboard: `hidden`/display:none would
        # take the picker away from everyone who does not use a mouse.
        self.assertIn('class="visually-hidden"', file_input.group(0))
        self.assertNotIn(" hidden", file_input.group(0).replace('class="visually-hidden"', ""))
        self.assertIn('aria-describedby="importFileHelp"', file_input.group(0))
        self.assertIn(".import-drop-zone:focus-within", self.source)

    def test_picker_and_drop_share_one_handler(self):
        self.assertEqual(self.source.count("async function handleImportWizardFiles("), 1)
        self.assertIn("if (files.length) handleImportWizardFiles(files);", self.source)
        self.assertIn("handleImportWizardFiles(Array.from(event.dataTransfer?.files || []));", self.source)
        # The upload itself is reached from that handler and nowhere else.
        self.assertEqual(self.source.count("await uploadImportSourceFile(file);"), 1)
        self.assertEqual(self.source.count("uploadImportSourceFile("), 2)

    def test_status_and_progress_sit_beside_the_control(self):
        self.assertIn('id="importFileMessage" role="status" aria-live="polite"', self.wizard)
        self.assertIn('<progress class="import-wizard-progress" id="importFileProgress"', self.wizard)

    def test_the_preview_is_asked_for_without_metadata_lookups(self):
        self.assertIn('uploadForm.append("metadataSuggestions", "0");', self.source)
        self.assertIn("metadataSuggestions: false", self.source)

    def test_choices_for_the_whole_file_reach_every_row(self):
        # Decisions are built from rowStates (every row), not from the review
        # queue (the first 200).
        self.assertIn("const rowStates = action.rowStates || [];", self.source)
        self.assertIn('if (action === "skip" && !seen.has(Number(index))) detailed.push({index: Number(index), action: "skip"});', self.source)


if __name__ == "__main__":
    unittest.main()
