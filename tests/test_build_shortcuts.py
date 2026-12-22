"""Exercise the real CLI without signing or writing into ios/dist."""
import plistlib
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock
from pathlib import Path

from ios import build_shortcuts
from ios.build_shortcuts import BLANK_OR_ATTACHMENT_REGEX

SCRIPT = Path(__file__).resolve().parents[1] / "ios/build_shortcuts.py"
VPS = {"Capture", "Backfill", "QuickNote", "NotesSync"}
CLOUD = {name + "-iCloud" for name in VPS - {"Backfill"}}
ACTION = "WFWorkflowActionIdentifier"
PARAM = "WFWorkflowActionParameters"
SSH = "is.workflow.actions.runsshscript"
MOVE = "com.apple.mobilenotes.MoveNotesToFolderLinkAction"
SSH_KEYS = ["WFSSHHost", "WFSSHPort", "WFSSHUser"]
FOLDERS = ["WFTextActionText", "container"]


def dictionaries(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from dictionaries(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from dictionaries(value)


def token(field):
    return field["Value"]["attachmentsByRange"]["{0, 1}"]


class ShortcutTests(unittest.TestCase):
    def build(self, *args, invalid=None):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, SCRIPT, "--unsigned-only", "--out-dir", tmp, *args],
                text=True, capture_output=True,
            )
            files = list(Path(tmp).iterdir())
            if invalid:
                self.assertEqual(result.returncode, 2)
                self.assertIn(invalid, result.stderr)
                self.assertFalse(files)
                return
            self.assertEqual(result.returncode, 0, result.stderr)
            workflows = {}
            for path in files:
                self.assertRegex(path.name, r"^ThoughtInbox-.+\.shortcut$")
                data = path.read_bytes()
                self.assertTrue(data.startswith(b"bplist00"))
                workflow = plistlib.loads(data)
                self.assertEqual(plistlib.dumps(workflow, fmt=plistlib.FMT_BINARY), data)
                workflows[path.stem.removeprefix("ThoughtInbox-")] = workflow
            return workflows

    def check_vps(self, workflows, fields, prompts):
        self.assertEqual(set(workflows), VPS)
        for name, workflow in workflows.items():
            actions = workflow["WFWorkflowActions"]
            ssh, = [a[PARAM] for a in actions if a[ACTION] == SSH]
            self.assertEqual([ssh[k] for k in SSH_KEYS], fields)
            self.assertEqual(ssh["WFSSHAuthenticationType"], "SSH Key")
            self.assertEqual(ssh["WFSSHScript"]["WFSerializationType"], "WFTextTokenString")
            self.assertEqual(ssh["WFInput"]["WFSerializationType"], "WFTextTokenAttachment")
            self.assertEqual(set(ssh), {*SSH_KEYS, "UUID", "WFInput", "WFSSHScript",
                                        "WFSSHAuthenticationType"})
            questions = workflow["WFWorkflowImportQuestions"]
            self.assertEqual([q["ParameterKey"] for q in questions],
                             prompts + (FOLDERS if name == "NotesSync" else []))
            for q in questions:
                if q["ParameterKey"] in SSH_KEYS:
                    self.assertIs(actions[q["ActionIndex"]][PARAM], ssh)
                    self.assertEqual(q["DefaultValue"], ssh[q["ParameterKey"]])

    def test_default_templates(self):
        workflows = self.build()
        self.check_vps(workflows, ["", "22", "vj"], SSH_KEYS)
        self.assertNotRegex(str(workflows), r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b")

    def test_prefill(self):
        workflows = self.build("--mode", "vps", "--host", "203.0.113.10",
                               "--port", "2222", "--user", "alice")
        self.check_vps(workflows, ["203.0.113.10", "2222", "alice"], [])
        self.check_vps(self.build("--host", "[::1]"), ["[::1]", "22", "vj"], SSH_KEYS[1:])

    def test_partial_and_explicit_defaults(self):
        self.check_vps(self.build("--host", "example.org"), ["example.org", "22", "vj"], SSH_KEYS[1:])
        self.check_vps(self.build("--port", "22", "--user", "vj"), ["", "22", "vj"], SSH_KEYS[:1])
        for port in ("1", "65535"):
            self.check_vps(self.build("--port", port), ["", port, "vj"], [SSH_KEYS[0], SSH_KEYS[2]])

    def test_invalid_ports(self):
        for port in ("-1", "0", "65536", "99999", "2.5", "abc"):
            with self.subTest(port=port):
                self.build("--port", port, invalid="--port")

    def test_valid_hosts(self):
        for host in ("203.0.113.10", "2001:db8::1", "[2001:db8::1]", "my-vps.example.com",
                     "localhost", "mybox", "a" * 63, ("a" * 63 + ".") * 3 + "b" * 61):
            with self.subTest(host=host):
                self.check_vps(self.build("--host", host), [host, "22", "vj"], SSH_KEYS[1:])

    def test_invalid_host_cannot_suppress_import_question(self):
        for host in ("", " ", "   ", "127.0.0.1\n", "ssh://example.com", "/example.org",
                     "user@example.com", "example.org:22", "?host", "#host", "[]", "[::1]:22",
                     "[fe80::1%bad scope]", "[fe80::1%en0]", "fe80::1%en0", "bad%zz",
                     "..", ".example.com", "example.com.", "bad..host", "bad_host", "bad-",
                     "x.-bad", "[203.0.113.10]", "2001:::1", "[2001:::1]", "a" * 64,
                     ("a" * 63 + ".") * 3 + "b" * 62):
            with self.subTest(host=host):
                self.build("--mode", "all", "--host", host, invalid="--host")

    def test_backfill_extension_filter(self):
        workflow = self.build()["Backfill"]
        actions = workflow["WFWorkflowActions"]
        ids = [a[ACTION].removeprefix("is.workflow.actions.") for a in actions]
        self.assertNotIn("text.match", ids)
        self.assertEqual(ids[5:8], ["text.replace", "count", "conditional"])
        ext, replace, count, guard = [a[PARAM] for a in actions[4:8]]
        self.assertEqual(replace["WFInput"], build_shortcuts.text_token_from_output(
            ext["UUID"], "File Extension", coerce_to_text=False))
        self.assertEqual(replace["WFReplaceTextFind"],
                         r"\A(?!(?:m4a|mp3|wav|aac|caf|ogg|opus|flac|md|txt)\z)[\s\S]*\z")
        self.assertEqual(replace["WFReplaceTextReplace"], "")
        self.assertIs(replace["WFReplaceTextCaseSensitive"], False)
        self.assertIs(replace["WFReplaceTextRegularExpression"], True)
        self.assertEqual(count["Input"], build_shortcuts.action_output_attachment(
            replace["UUID"], "Updated Text"))
        self.assertEqual(count["WFCountType"], "Characters")
        self.assertEqual(guard["WFInput"], {
            "Type": "Variable",
            "Variable": build_shortcuts.action_output_attachment(count["UUID"], "Count"),
        })
        self.assertEqual((guard["WFControlFlowMode"], guard["WFCondition"],
                          guard["WFNumberValue"]), (0, 2, "0"))
        self.assertEqual(actions[10][ACTION], SSH)
        self.assertEqual([q["ActionIndex"] for q in workflow["WFWorkflowImportQuestions"]],
                         [10, 10, 10])

    def test_notes_destination_question(self):
        workflows = self.build("--mode", "all")
        for name in ("NotesSync", "NotesSync-iCloud"):
            with self.subTest(name=name):
                workflow = workflows[name]
                question, = [q for q in workflow["WFWorkflowImportQuestions"]
                             if q["ParameterKey"] == "container"]
                self.assertNotIn("DefaultValue", question)
                self.assertEqual(workflow["WFWorkflowActions"][question["ActionIndex"]][ACTION], MOVE)

    def test_all_graphs(self):
        workflows = self.build("--mode", "all")
        self.assertEqual(set(workflows), VPS | CLOUD)
        self.assertEqual(workflows, {**self.build(), **self.build("--mode", "icloud")})
        used = set()
        for name, workflow in workflows.items():
            outputs, stack, otherwise = set(), [], set()
            for action in workflow["WFWorkflowActions"]:
                p = action[PARAM]
                for item in dictionaries(p):
                    if item.get("Type") == "ActionOutput":
                        self.assertIn(item["OutputUUID"], outputs, name)
                    if "VariableName" in item:
                        self.assertIn(item["VariableName"], ("Repeat Item", "SyncedNotes"))
                        if item["VariableName"] == "Repeat Item":
                            self.assertTrue(any(a.endswith(".repeat.each") for a, _ in stack))
                if "WFDate" in p:
                    self.assertEqual(p["WFDate"]["WFSerializationType"], "WFTextTokenString")
                    self.assertIn(token(p["WFDate"])["Type"], ("Variable", "ActionOutput"))
                if "UUID" in p:
                    outputs.add(p["UUID"])
                self.assertEqual("GroupingIdentifier" in p, "WFControlFlowMode" in p)
                if "GroupingIdentifier" in p:
                    pair = action[ACTION], p["GroupingIdentifier"]
                    mode = p["WFControlFlowMode"]
                    if mode == 0:
                        stack.append(pair)
                    else:
                        self.assertEqual(stack[-1], pair)
                        if mode == 1:
                            self.assertTrue(pair[0].endswith(".conditional"))
                            self.assertNotIn(pair, otherwise)
                            otherwise.add(pair)
                        else:
                            self.assertEqual(mode, 2)
                            stack.pop()
                for key in ("UUID", "GroupingIdentifier"):
                    if key in p and (key == "UUID" or p["WFControlFlowMode"] == 0):
                        identifier = uuid.UUID(p[key])
                        self.assertNotIn(identifier, used)
                        used.add(identifier)
            self.assertFalse(stack, name)

    def test_icloud_save_pipeline(self):
        workflows = self.build("--mode", "icloud")
        self.assertEqual(set(workflows), CLOUD)
        for name, workflow in workflows.items():
            voice = name.startswith("Capture")
            notes = name.startswith("NotesSync")
            actions = workflow["WFWorkflowActions"]
            ids = [a[ACTION].removeprefix("is.workflow.actions.") for a in actions]
            p = [a[PARAM] for a in actions]
            self.assertNotIn("runsshscript", ids)
            self.assertNotIn("file.delete", ids)
            self.assertEqual([q["ParameterKey"] for q in workflow["WFWorkflowImportQuestions"]],
                             FOLDERS if notes else [])
            i = ids.index("format.date")
            self.assertEqual(ids[i:i+4], ["format.date", "setitemname", "file.createfolder", "documentpicker.save"])
            date, rename, folder, save = p[i:i+4]
            self.assertEqual(date["WFDateFormatStyle"], "Custom")
            self.assertEqual(date["WFDateFormat"], "yyyyMMdd'T'HHmmss")
            self.assertEqual(token(rename["WFName"])["OutputUUID"], date["UUID"])
            self.assertEqual(rename["WFName"]["Value"]["string"], "\ufffc.m4a" if voice else "\ufffc.md")
            self.assertEqual(rename["WFInput"]["Value"]["OutputUUID"], p[4 if notes else 0]["UUID"])
            self.assertEqual(folder["WFFilePath"], "thought-inbox")
            self.assertEqual(folder["WFFolder"], save["WFFolder"])
            self.assertEqual(save["WFFolder"]["fileLocation"], {"WFFileLocationType": "Shortcuts", "relativeSubpath": ""})
            self.assertEqual(save["WFFileDestinationPath"], "thought-inbox/")
            self.assertEqual(save["WFInput"]["Value"]["OutputUUID"], rename["UUID"])
            self.assertIs(save["WFAskWhereToSave"], False)
            self.assertIs(save["WFSaveFileOverwrite"], False)
            if not notes:
                self.assertEqual(ids[0], "recordaudio" if voice else "ask")
                self.assertEqual(p[i-1]["WFDateActionMode"], "Current Date")
                self.assertEqual(token(date["WFDate"])["OutputUUID"], p[i-1]["UUID"])
                self.assertEqual(ids[i+4], "notification")
                self.assertEqual(p[i+4]["WFNotificationActionBody"],
                                 ("Saved" if voice else "Note saved") + " to iCloud Thought Inbox")
                if not voice:
                    self.assertIs(p[0]["WFAllowsMultilineText"], True)
            if not voice:
                j = ids.index("text.replace")
                self.assertEqual(p[j]["WFReplaceTextFind"], BLANK_OR_ATTACHMENT_REGEX)
                self.assertIs(p[j]["WFReplaceTextRegularExpression"], True)
                self.assertEqual(p[j+1]["WFCountType"], "Characters")
                self.assertEqual((p[j+2]["WFCondition"], p[j+2]["WFNumberValue"]), (2, "0"))

    def test_notes_guards_and_move(self):
        workflow = self.build("--mode", "icloud")["NotesSync-iCloud"]
        actions = workflow["WFWorkflowActions"]
        ids = [a[ACTION].removeprefix("is.workflow.actions.") for a in actions]
        p = [a[PARAM] for a in actions]
        self.assertEqual(ids[:5], ["gettext", "filter.notes", "repeat.each", "conditional", "gettext"])
        self.assertEqual(p[0]["WFTextActionText"], "ThoughtInbox")
        predicate, = p[1]["WFContentItemFilter"]["Value"]["WFActionParameterFilterTemplates"]
        self.assertEqual((predicate["Property"], predicate["Operator"], predicate["Values"]), ("Folder", 4, {}))
        self.assertEqual((p[1]["WFContentItemSortProperty"], p[1]["WFContentItemSortOrder"]),
                         ("Creation Date", "Oldest First"))
        self.assertEqual(p[3]["WFCondition"], 4)
        self.assertEqual(token(p[3]["WFConditionalActionString"])["OutputUUID"], p[0]["UUID"])
        for value, key in [(p[3]["WFInput"]["Variable"]["Value"], "folder"),
                           (token(p[4]["WFTextActionText"]), "contents"),
                           (token(p[8]["WFDate"]), "creationDate")]:
            self.assertEqual(value["VariableName"], "Repeat Item")
            info = value["Aggrandizements"][0]["PropertyUserInfo"]
            self.assertEqual(info["WFLinkEntityContentPropertyUserInfoPropertyIdentifier"], key)
        self.assertEqual(ids[11:17], ["documentpicker.save", MOVE, "appendvariable",
                                     "conditional", "conditional", "repeat.each"])
        self.assertEqual([q["ActionIndex"] for q in workflow["WFWorkflowImportQuestions"]], [0, 12])
        self.assertEqual(p[12]["entities"]["Value"]["VariableName"], "Repeat Item")
        self.assertEqual(p[13]["WFVariableName"], "SyncedNotes")
        self.assertEqual(p[17]["Input"]["Value"]["VariableName"], "SyncedNotes")
        self.assertEqual((p[18]["WFCondition"], p[18]["WFNumberValue"]), (2, "0"))
        body = p[19]["WFNotificationActionBody"]
        self.assertEqual(body["Value"]["attachmentsByRange"]["{7, 1}"]["OutputUUID"], p[17]["UUID"])
        self.assertEqual(body["Value"]["string"], "Synced \ufffc note(s) to iCloud Thought Inbox")

    def assert_refused(self, *args):
        dist = SCRIPT.parent / "dist"

        def snapshot():
            return {p.relative_to(dist): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in dist.rglob("*")}

        before = snapshot()
        result = subprocess.run(
            [sys.executable, SCRIPT, "--unsigned-only", "--host", "mock.example.invalid", *args],
            text=True, capture_output=True,
        )
        self.assertEqual(snapshot(), before)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Refusing", result.stderr)

    def test_refuse_prefill_into_dist(self):
        self.assert_refused()
        for name in ("dist", "DIST", "dist/subdir", "DIST/subdir"):
            with self.subTest(name=name):
                self.assert_refused("--out-dir", SCRIPT.parent / name)

    def test_refuse_symlinked_dist(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            alias = Path(tmp) / "alias"
            alias.symlink_to(SCRIPT.parent / "dist", target_is_directory=True)
            self.assert_refused("--out-dir", alias)
            self.assert_refused("--out-dir", alias / "missing")

    def test_out_dir_swapped_during_signing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist, out, original = root / "dist", root / "out", root / "original"
            dist.mkdir()
            before = dist.stat().st_mtime_ns

            def fake_sign(cmd, **kwargs):
                if not original.exists():
                    out.rename(original)
                    out.symlink_to(dist, target_is_directory=True)
                Path(cmd[cmd.index("--output") + 1]).write_bytes(b"AEA1mock")
                return subprocess.CompletedProcess(cmd, 0)

            with mock.patch.object(build_shortcuts, "__file__", str(root / SCRIPT.name)), \
                    mock.patch("shutil.which", return_value="shortcuts"), \
                    mock.patch("subprocess.run", side_effect=fake_sign):
                result = build_shortcuts.main(["--out-dir", str(out), "--host", "mock.example.invalid"])
            self.assertEqual(result, 0)
            self.assertEqual(list(dist.iterdir()), [])
            self.assertEqual(dist.stat().st_mtime_ns, before)
            self.assertEqual({p.name: p.read_bytes() for p in original.iterdir()},
                             {f"ThoughtInbox-{name}.shortcut": b"AEA1mock" for name in VPS})

    def test_refuse_output_symlinks(self):
        filename = "ThoughtInbox-Capture.shortcut"
        for name in (filename, f".{filename}.tmp"):
            with self.subTest(name=name), tempfile.TemporaryDirectory(dir="/tmp") as tmp:
                link = Path(tmp) / name
                link.symlink_to(SCRIPT.parent / "dist" / filename)
                self.assert_refused("--out-dir", tmp)
                self.assertTrue(link.is_symlink())
                self.assertEqual(list(Path(tmp).iterdir()), [link])


if __name__ == "__main__":
    unittest.main()
