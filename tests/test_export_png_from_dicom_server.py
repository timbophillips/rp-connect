import importlib.util
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "export_png_from_dicom_server", ROOT / "scripts" / "dicom-export" / "export-png-from-dicom-server.py")
export = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(export)

AXIAL = "1\\0\\0\\0\\1\\0"
CORONAL = "1\\0\\0\\0\\0\\-1"


def instance(number, z=None, orientation=AXIAL, **tags):
    main = {"InstanceNumber": str(number), **tags}
    if z is not None:
        main.update(ImageOrientationPatient=orientation, ImagePositionPatient=f"0\\0\\{z}")
    return {"ID": f"id{number}", "MainDicomTags": main}


class PlanFramesTests(unittest.TestCase):
    def test_axial_stack_is_ordered_superior_to_inferior(self):
        frames, plane, ordering, spacing = export.plan_frames(
            [instance(1, -10), instance(2, 20), instance(3, 5)])
        self.assertEqual((plane, ordering, spacing), ("AXIAL", "anatomical", 15.0))
        self.assertEqual([f["file"] for f in frames], ["0001_z+20.0.png", "0002_z+5.0.png", "0003_z-10.0.png"])

    def test_sagittal_runs_left_to_right_and_coronal_anterior_to_posterior(self):
        def at(number, position, orientation):
            inst = instance(number, 0, orientation)
            inst["MainDicomTags"]["ImagePositionPatient"] = position
            return inst

        sagittal = "0\\1\\0\\0\\0\\-1"
        frames, plane, _, _ = export.plan_frames([at(1, "-20\\0\\0", sagittal), at(2, "30\\0\\0", sagittal)])
        self.assertEqual(plane, "SAGITTAL")
        self.assertEqual([f["location"] for f in frames], ["x+30.0", "x-20.0"])  # +x is patient left
        frames, plane, _, _ = export.plan_frames([at(1, "0\\40\\0", CORONAL), at(2, "0\\-10\\0", CORONAL)])
        self.assertEqual(plane, "CORONAL")
        self.assertEqual([f["location"] for f in frames], ["y-10.0", "y+40.0"])  # -y is anterior

    def test_repeated_positions_are_grouped_by_phase(self):
        frames, _, ordering, _ = export.plan_frames([
            instance(n, z, TemporalPositionIdentifier=str(t))
            for n, (t, z) in enumerate([(2, 0), (1, 0), (2, 5), (1, 5)], 1)])
        self.assertEqual(ordering, "anatomical-by-phase")
        self.assertEqual([f["location"] for f in frames], ["t1_z+5.0", "t1_z+0.0", "t2_z+5.0", "t2_z+0.0"])

    def test_repeated_positions_without_phase_tags_use_acquisition_order(self):
        frames, _, ordering, _ = export.plan_frames([instance(2, 0), instance(1, 0)])
        self.assertEqual(ordering, "acquisition")
        self.assertEqual([f["instance_number"] for f in frames], [1, 2])

    def test_odd_orientation_reference_image_does_not_block_anatomical_order(self):
        frames, plane, ordering, _ = export.plan_frames(
            [instance(1, 0, CORONAL)] + [instance(n, z) for n, z in ((2, 0), (3, 3), (4, 6), (5, 9))])
        self.assertEqual((plane, ordering), ("AXIAL", "anatomical"))
        self.assertEqual(frames[0]["location"], "ref-y+0.0")
        self.assertEqual([f["index"] for f in frames], [1, 2, 3, 4, 5])
        self.assertEqual(frames[1]["file"], "0002_z+9.0.png")

    def test_multiframe_instances_are_labelled_by_instance_and_frame(self):
        frames, plane, ordering, _ = export.plan_frames(
            [instance(2, NumberOfFrames="2"), instance(1, NumberOfFrames="1")])
        self.assertEqual((plane, ordering), (None, "acquisition"))
        self.assertEqual([f["file"] for f in frames], ["0001.png", "0002_i2-f001.png", "0003_i2-f002.png"])


class CtWindowTests(unittest.TestCase):
    def test_windows_follow_body_region_and_angio_hints(self):
        self.assertEqual(set(export.ct_windows("CT BRAIN", None)), {"brain", "bone"})
        self.assertEqual(set(export.ct_windows("CTA CHEST")), {"soft-tissue", "lung", "bone", "angio"})


@unittest.skipIf(export.IMPORT_ERROR, "numpy/pydicom/Pillow not installed")
class AutoWindowTests(unittest.TestCase):
    def test_shutter_and_saturated_pixels_are_ignored(self):
        values = export.np.concatenate([
            export.np.zeros(5000), export.np.linspace(100, 200, 5000), export.np.full(100, 4095)])
        low, high = export.auto_window(values)
        self.assertGreater(low, 99)
        self.assertLess(high, 201)


class SearchTests(unittest.TestCase):
    def test_date_ranges_expand_partial_dates(self):
        self.assertEqual(export.dicom_date_range("2024-02"), "20240201-20240229")
        self.assertEqual(export.dicom_date_range("2023..2024-06"), "20230101-20240630")
        self.assertEqual(export.dicom_date_range("..2024-12-05"), "-20241205")
        with self.assertRaises(ValueError):
            export.dicom_date_range("2024-13")

    def test_search_text_splits_filters_from_words(self):
        self.assertEqual(export.parse_search("smith mod:ct brain date:2024"),
                         {"terms": ["smith", "brain"], "modality": "CT", "date": "20240101-20241231"})

    def test_free_text_unions_fields_then_requires_every_word(self):
        studies = [
            {"ID": "s1", "MainDicomTags": {"StudyDate": "20240101", "StudyDescription": "CT BRAIN"},
             "PatientMainDicomTags": {"PatientName": "SMITH^JOHN", "PatientID": "P1"}},
            {"ID": "s2", "MainDicomTags": {"StudyDate": "20240301", "StudyDescription": "MRI BRAIN"},
             "PatientMainDicomTags": {"PatientName": "SMITH^JANE", "PatientID": "P2"}},
            {"ID": "s3", "MainDicomTags": {"StudyDate": "20240201", "StudyDescription": "CT CHEST"},
             "PatientMainDicomTags": {"PatientName": "BRAINARD^AL", "PatientID": "P3"}},
        ]
        queries = []

        class FakeOrthanc:
            def post(self, path, body):
                queries.append(body["Query"])
                (field, pattern), = body["Query"].items()
                tags = lambda s: {**s["MainDicomTags"], **s["PatientMainDicomTags"]}
                return [s for s in studies if export.fnmatch.fnmatchcase(tags(s).get(field, "").lower(), pattern.lower())]

        rows, total = export.Catalog(FakeOrthanc()).studies("brain smith", page=0, page_size=1)
        self.assertNotIn("StudyInstanceUID", {k for q in queries for k in q})  # UIDs can't be wildcard-matched
        self.assertEqual((total, [r["id"] for r in rows]), (2, ["s2"]))  # newest first, paged


class HistoryTests(unittest.TestCase):
    def test_history_keeps_newest_unique_selections_per_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "history.json"
            export.record_history(path, [("study", "a")], Path(tmp) / "one", "http://orthanc/")
            export.record_history(path, [("series", "b"), ("series", "b")], Path(tmp) / "two", "http://orthanc")
            export.record_history(path, [("study", "a")], Path(tmp) / "three", "http://orthanc")
            export.record_history(path, [("study", "c")], Path(tmp) / "four", "http://other")
            entries = export.load_history(path, "http://orthanc")
        self.assertEqual([e["items"] for e in entries],
                         [[{"level": "study", "id": "a"}], [{"level": "series", "id": "b"}]])
        self.assertEqual(Path(entries[0]["out"]).name, "three")


class OutputFolderTests(unittest.TestCase):
    def test_typed_folders_report_problems_instead_of_raising(self):
        self.assertEqual(export.parse_output("  ")[1], "Enter an output folder.")
        self.assertIn("~/downloads/dp", export.parse_output("~\\downloads\\dp")[1])
        self.assertIn("home folder", export.parse_output("~no-such-user-xyz/out")[1])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(export.parse_output(f"{tmp}/new"), (Path(tmp) / "new", None))
            (Path(tmp) / "full").mkdir()
            (Path(tmp) / "full" / "f").touch()
            self.assertIn("not empty", export.parse_output(f"{tmp}/full")[1])


try:
    import textual  # noqa: F401
except ImportError:
    textual = None


@unittest.skipIf(textual is None, "textual not installed")
class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_select_page_open_study_and_export(self):
        def study(n):
            return {"level": "study", "id": f"s{n}", "date": f"2024-01-{n:02d}", "time": None, "patient_name": "DOE, JO",
                    "patient_id": "P1", "sex": "F", "age": 40, "modalities": ["CT"], "description": f"CT {n}",
                    "accession": None, "series": 1, "images": 10}

        class FakeCatalog:
            orthanc = type("O", (), {"url": "http://orthanc"})()

            def studies(self, search="", page=0, page_size=20, patient=None):
                rows = [study(n) for n in range(1, 4)]
                return rows[page * page_size:(page + 1) * page_size], len(rows)

            def series(self, study_id):
                return [{"level": "series", "id": f"{study_id}-se1", "number": 1, "modality": "CT",
                         "description": "AX", "date": None, "time": None, "images": 10}]

        with tempfile.TemporaryDirectory() as tmp:
            app = export.browser_app(FakeCatalog(), Path(tmp) / "out", True, Path(tmp) / "h.json", page_size=2)
            async with app.run_test() as pilot:
                await pilot.pause(0.3)
                await pilot.press("space")      # select s1, cursor moves to s2
                await pilot.press("enter")      # open s2's series
                await pilot.pause(0.3)
                await pilot.press("space", "escape", "n")
                await pilot.pause(0.3)
                await pilot.press("space")      # s3 on page 2
                await pilot.press("x")
                await pilot.pause(0.2)
                await pilot.press("enter")      # accept the export dialog
            result = app.return_value
        self.assertEqual(result["items"], [("study", "s1"), ("series", "s2-se1"), ("study", "s3")])
        self.assertTrue(result["anonymise"])
        self.assertEqual(result["out"], Path(tmp) / "out")


if __name__ == "__main__":
    unittest.main()
