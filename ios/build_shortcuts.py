#!/usr/bin/env python3
"""Build (and optionally sign on macOS) Apple Shortcuts for thought-inbox.

Generates four QA-hardened, self-contained shortcuts with interactive Import
Questions (VPS Host, Port, Username — plus Apple Notes folder guards for
NotesSync) so users never have to drag actions manually or edit hardcoded
server addresses:

  Zero-loss offline design (Capture & QuickNote):
    Apple Shortcuts' `Run Script Over SSH` aborts immediately on network failure
    or timeout, so an `Otherwise` branch after SSH is unreachable when offline.
    Both Capture and QuickNote therefore save a uniquely timestamped file to
    `Shortcuts/thought-inbox/` BEFORE running SSH, and delete that local copy
    only when the server reply begins with `SAVED_OK_ENCRYPTED`.

  Phase 1 (Voice):
  - ThoughtInbox-Capture.shortcut   Record audio -> save `<ts>.m4a` locally ->
                                    SSH forced-command upload (`m4a <ISO>`) ->
                                    delete local copy + receipt notification if
                                    reply begins with `SAVED_OK_ENCRYPTED`.
  - ThoughtInbox-Backfill.shortcut  Read `Shortcuts/thought-inbox/` -> whitelist
                                    filter (`m4a|mp3|wav|aac|caf|ogg|opus|flac|md|txt`)
                                    -> upload `<ext> <Creation Date ISO8601>` ->
                                    delete local copy if reply begins with
                                    `SAVED_OK_ENCRYPTED`.

  Phase 2 (Multi-Modal Text & Apple Notes over the same SSH/GPG pipeline):
  - ThoughtInbox-QuickNote.shortcut Ask for multi-line text -> strip whitespace
                                    & U+FFFC and require character count > 0 ->
                                    save `<ts>.md` locally -> SSH upload
                                    (`md <ISO>`) -> delete local copy + receipt
                                    notification if reply begins with
                                    `SAVED_OK_ENCRYPTED`.
  - ThoughtInbox-NotesSync.shortcut Foreground Apple Notes sync: Find Notes
                                    filtered by real `FolderEntity` (ships unset
                                    as fail-closed `Choose` -> 0 notes until user
                                    taps `Choose` once in editor to bind their
                                    `ThoughtInbox` folder) -> verify `Note.Folder`
                                    equals expected source folder name ->
                                    explicitly extract `Body` (`contents`), strip
                                    whitespace & U+FFFC, require character count
                                    > 0 -> upload `Body` with `md <Creation Date
                                    ISO8601>` -> move synced note to destination
                                    folder (Import Question) if reply begins with
                                    `SAVED_OK_ENCRYPTED` -> summary notification.

Usage:
  # On macOS (builds and signs for anyone via Apple's `shortcuts sign`):
  python3 ios/build_shortcuts.py

  # On Linux / CI or for auditing raw plist output without signing:
  python3 ios/build_shortcuts.py --unsigned-only
"""

from __future__ import annotations

import argparse
import pathlib
import plistlib
import shutil
import subprocess
import tempfile
from typing import Any

# Deterministic UUIDs keep generated plists reproducible for auditing.
CAPTURE_RECORD_UUID = "A1000001-0000-4000-8000-000000000001"
CAPTURE_DATE_UUID = "A1000001-0000-4000-8000-000000000010"
CAPTURE_FILETS_UUID = "A1000001-0000-4000-8000-000000000011"
CAPTURE_ISO_UUID = "A1000001-0000-4000-8000-000000000012"
CAPTURE_RENAME_UUID = "A1000001-0000-4000-8000-000000000013"
CAPTURE_MKDIR_UUID = "A1000001-0000-4000-8000-000000000004"
CAPTURE_SAVE_UUID = "A1000001-0000-4000-8000-000000000005"
CAPTURE_SSH_UUID = "A1000001-0000-4000-8000-000000000002"
CAPTURE_IF_GROUP = "A1000001-0000-4000-8000-000000000003"
CAPTURE_DELETE_UUID = "A1000001-0000-4000-8000-000000000014"

BACKFILL_GETFOLDER_UUID = "B1000001-0000-4000-8000-000000000001"
BACKFILL_EXISTS_GROUP = "B1000001-0000-4000-8000-000000000002"
BACKFILL_LIST_UUID = "B1000001-0000-4000-8000-000000000003"
BACKFILL_REPEAT_GROUP = "B1000001-0000-4000-8000-000000000004"
BACKFILL_EXT_UUID = "B1000001-0000-4000-8000-000000000008"
BACKFILL_MATCH_UUID = "B1000001-0000-4000-8000-00000000000B"
BACKFILL_ALLOWED_GROUP = "B1000001-0000-4000-8000-00000000000C"
BACKFILL_CDATE_UUID = "B1000001-0000-4000-8000-000000000009"
BACKFILL_FMT_DATE_UUID = "B1000001-0000-4000-8000-00000000000A"
BACKFILL_SSH_UUID = "B1000001-0000-4000-8000-000000000005"
BACKFILL_OK_GROUP = "B1000001-0000-4000-8000-000000000006"
BACKFILL_DELETE_UUID = "B1000001-0000-4000-8000-000000000007"

QUICKNOTE_ASK_UUID = "C1000001-0000-4000-8000-000000000001"
QUICKNOTE_STRIP_UUID = "C1000001-0000-4000-8000-00000000000C"
QUICKNOTE_CHARCOUNT_UUID = "C1000001-0000-4000-8000-00000000000D"
QUICKNOTE_NONEMPTY_GROUP = "C1000001-0000-4000-8000-000000000002"
QUICKNOTE_DATE_UUID = "C1000001-0000-4000-8000-000000000005"
QUICKNOTE_FILETS_UUID = "C1000001-0000-4000-8000-000000000006"
QUICKNOTE_ISO_UUID = "C1000001-0000-4000-8000-00000000000A"
QUICKNOTE_RENAME_UUID = "C1000001-0000-4000-8000-000000000007"
QUICKNOTE_MKDIR_UUID = "C1000001-0000-4000-8000-000000000008"
QUICKNOTE_SAVE_UUID = "C1000001-0000-4000-8000-000000000009"
QUICKNOTE_SSH_UUID = "C1000001-0000-4000-8000-000000000003"
QUICKNOTE_OK_GROUP = "C1000001-0000-4000-8000-000000000004"
QUICKNOTE_DELETE_UUID = "C1000001-0000-4000-8000-00000000000B"

NOTESYNC_FOLDER_TEXT_UUID = "D1000001-0000-4000-8000-000000000001"
NOTESYNC_FIND_UUID = "D1000001-0000-4000-8000-000000000002"
NOTESYNC_REPEAT_GROUP = "D1000001-0000-4000-8000-000000000003"
NOTESYNC_FOLDER_GUARD_GROUP = "D1000001-0000-4000-8000-00000000000B"
NOTESYNC_BODY_UUID = "D1000001-0000-4000-8000-00000000000D"
NOTESYNC_STRIP_UUID = "D1000001-0000-4000-8000-00000000000E"
NOTESYNC_CHARCOUNT_UUID = "D1000001-0000-4000-8000-00000000000F"
NOTESYNC_TEXT_GUARD_GROUP = "D1000001-0000-4000-8000-00000000000C"
NOTESYNC_FMTDATE_UUID = "D1000001-0000-4000-8000-000000000004"
NOTESYNC_SSH_UUID = "D1000001-0000-4000-8000-000000000005"
NOTESYNC_OK_GROUP = "D1000001-0000-4000-8000-000000000006"
NOTESYNC_MOVE_UUID = "D1000001-0000-4000-8000-000000000007"
NOTESYNC_APPEND_VAR_UUID = "D1000001-0000-4000-8000-000000000008"
NOTESYNC_COUNT_UUID = "D1000001-0000-4000-8000-000000000009"
NOTESYNC_NOTIFY_GROUP = "D1000001-0000-4000-8000-00000000000A"

FALLBACK_SUBDIR = "thought-inbox"
NOTIFICATION_TITLE = "Thought Inbox"
# Strict machine-readable prefix emitted only after successful GPG encryption.
SUCCESS_PREFIX = "SAVED_OK_ENCRYPTED"
DEFAULT_SSH_PORT = "22"
DEFAULT_SSH_USER = "vj"
DEFAULT_NOTES_INBOX_FOLDER = "ThoughtInbox"
AUDIO_SCRIPT_ARG = "m4a"
NOTE_SCRIPT_ARG = "md"
ALLOWED_EXT_REGEX = "^(m4a|mp3|wav|aac|caf|ogg|opus|flac|md|txt)$"
# Strip all Unicode whitespace (\s, \p{Z} including U+3000 fullwidth space),
# zero-width chars, and U+FFFC (Apple Notes attachment object placeholder).
BLANK_OR_ATTACHMENT_REGEX = r"[\s\p{Z}" + "\u200b\u200c\u200d\ufeff\ufffc]+"

# Portable Shortcuts folder reference (requires no device-specific bookmark).
SHORTCUTS_ROOT_FOLDER: dict[str, Any] = {
    "displayName": "Shortcuts",
    "fileLocation": {
        "WFFileLocationType": "Shortcuts",
        "relativeSubpath": "",
    },
    "filename": "Documents",
}


def action_output_value(
    output_uuid: str,
    output_name: str,
    *,
    coerce_to_text: bool = False,
    aggrandizements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "OutputName": output_name,
        "OutputUUID": output_uuid,
        "Type": "ActionOutput",
    }
    aggs: list[dict[str, Any]] = []
    if aggrandizements:
        aggs.extend(aggrandizements)
    if coerce_to_text:
        aggs.append(
            {
                "CoercionItemClass": "WFStringContentItem",
                "Type": "WFCoercionVariableAggrandizement",
            }
        )
    if aggs:
        value["Aggrandizements"] = aggs
    return value


def action_output_attachment(
    output_uuid: str,
    output_name: str,
    *,
    coerce_to_text: bool = False,
    aggrandizements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "Value": action_output_value(
            output_uuid,
            output_name,
            coerce_to_text=coerce_to_text,
            aggrandizements=aggrandizements,
        ),
        "WFSerializationType": "WFTextTokenAttachment",
    }


def variable_value(
    variable_name: str,
    *,
    coerce_to_text: bool = False,
    aggrandizements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "Type": "Variable",
        "VariableName": variable_name,
    }
    aggs: list[dict[str, Any]] = []
    if aggrandizements:
        aggs.extend(aggrandizements)
    if coerce_to_text:
        aggs.append(
            {
                "CoercionItemClass": "WFStringContentItem",
                "Type": "WFCoercionVariableAggrandizement",
            }
        )
    if aggs:
        value["Aggrandizements"] = aggs
    return value


def variable_attachment(
    variable_name: str,
    *,
    coerce_to_text: bool = False,
    aggrandizements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "Value": variable_value(
            variable_name,
            coerce_to_text=coerce_to_text,
            aggrandizements=aggrandizements,
        ),
        "WFSerializationType": "WFTextTokenAttachment",
    }


def text_token_string(parts: list[str | dict[str, Any]]) -> dict[str, Any]:
    """Compose a WFTextTokenString from literal strings and raw variable dicts.

    Note: WFDateFieldParameter (`is.workflow.actions.format.date` -> `WFDate`)
    ONLY accepts WFTextTokenString (NOT WFTextTokenAttachment).
    """
    chunks: list[str] = []
    attachments: dict[str, dict[str, Any]] = {}
    utf16_offset = 0
    for part in parts:
        if isinstance(part, str):
            chunks.append(part)
            utf16_offset += len(part.encode("utf-16-le")) // 2
        else:
            chunks.append("\ufffc")
            attachments[f"{{{utf16_offset}, 1}}"] = part
            utf16_offset += 1
    return {
        "Value": {
            "attachmentsByRange": attachments,
            "string": "".join(chunks),
        },
        "WFSerializationType": "WFTextTokenString",
    }


def text_token_from_output(
    output_uuid: str,
    output_name: str,
    coerce_to_text: bool = True,
) -> dict[str, Any]:
    return text_token_string(
        [
            action_output_value(
                output_uuid, output_name, coerce_to_text=coerce_to_text
            )
        ]
    )


def make_ssh_import_questions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ssh_indices = [
        idx
        for idx, act in enumerate(actions)
        if act.get("WFWorkflowActionIdentifier") == "is.workflow.actions.runsshscript"
    ]
    if len(ssh_indices) != 1:
        raise ValueError(f"Expected exactly 1 SSH action, found {len(ssh_indices)}")
    ssh_idx = ssh_indices[0]
    return [
        {
            "ActionIndex": ssh_idx,
            "Category": "Parameter",
            "DefaultValue": "",
            "ParameterKey": "WFSSHHost",
            "Text": "Relay VPS host or IP address (e.g. 203.0.113.10)",
        },
        {
            "ActionIndex": ssh_idx,
            "Category": "Parameter",
            "DefaultValue": DEFAULT_SSH_PORT,
            "ParameterKey": "WFSSHPort",
            "Text": f"VPS SSH port (default: {DEFAULT_SSH_PORT})",
        },
        {
            "ActionIndex": ssh_idx,
            "Category": "Parameter",
            "DefaultValue": DEFAULT_SSH_USER,
            "ParameterKey": "WFSSHUser",
            "Text": f"VPS SSH username (default: {DEFAULT_SSH_USER})",
        },
    ]


def find_action_index_by_uuid(actions: list[dict[str, Any]], uuid: str) -> int:
    for idx, act in enumerate(actions):
        if act.get("WFWorkflowActionParameters", {}).get("UUID") == uuid:
            return idx
    raise ValueError(f"Action UUID not found: {uuid}")


def wrap_workflow(
    actions: list[dict[str, Any]],
    *,
    icon_color: int,
    icon_glyph: int,
    extra_import_questions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    questions = make_ssh_import_questions(actions)
    if extra_import_questions:
        questions.extend(extra_import_questions)
    return {
        "WFWorkflowActions": actions,
        "WFWorkflowClientVersion": "2605.0.5",
        "WFWorkflowHasOutputFallback": False,
        "WFWorkflowHasShortcutInputVariables": False,
        "WFWorkflowIcon": {
            "WFWorkflowIconGlyphNumber": icon_glyph,
            "WFWorkflowIconStartColor": icon_color,
        },
        "WFWorkflowImportQuestions": questions,
        "WFWorkflowInputContentItemClasses": [],
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowTypes": ["NCWidget", "WatchKit"],
    }


def build_capture_workflow() -> dict[str, Any]:
    """Shortcut A: ThoughtInbox-Capture (save-first zero-loss voice capture)."""
    actions: list[dict[str, Any]] = [
        # 0. Record Audio (Immediately -> On Tap)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.recordaudio",
            "WFWorkflowActionParameters": {
                "UUID": CAPTURE_RECORD_UUID,
                "WFRecordingCompression": "Normal",
                "WFRecordingEnd": "On Tap",
                "WFRecordingStart": "Immediately",
            },
        },
        # 1. Capture current timestamp once for both filename and ISO upload tag
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.date",
            "WFWorkflowActionParameters": {
                "UUID": CAPTURE_DATE_UUID,
                "WFDateActionMode": "Current Date",
            },
        },
        # 2. Format filename timestamp -> yyyyMMdd'T'HHmmss (WFTextTokenString)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.format.date",
            "WFWorkflowActionParameters": {
                "UUID": CAPTURE_FILETS_UUID,
                "WFDate": text_token_from_output(
                    CAPTURE_DATE_UUID, "Date", coerce_to_text=False
                ),
                "WFDateFormat": "yyyyMMdd'T'HHmmss",
                "WFDateFormatStyle": "Custom",
            },
        },
        # 3. Format ISO 8601 timestamp with time for ssh-ingest.sh
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.format.date",
            "WFWorkflowActionParameters": {
                "UUID": CAPTURE_ISO_UUID,
                "WFDate": text_token_from_output(
                    CAPTURE_DATE_UUID, "Date", coerce_to_text=False
                ),
                "WFDateFormatStyle": "ISO 8601",
                "WFISO8601IncludeTime": True,
            },
        },
        # 4. Name recording uniquely "<yyyyMMddTHHmmss>.m4a"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.setitemname",
            "WFWorkflowActionParameters": {
                "UUID": CAPTURE_RENAME_UUID,
                "WFDontIncludeFileExtension": True,
                "WFInput": action_output_attachment(
                    CAPTURE_RECORD_UUID, "Recorded Audio"
                ),
                "WFName": text_token_string(
                    [
                        action_output_value(CAPTURE_FILETS_UUID, "Formatted Date"),
                        f".{AUDIO_SCRIPT_ARG}",
                    ]
                ),
            },
        },
        # 5. Ensure Shortcuts/thought-inbox/ exists (idempotent)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.file.createfolder",
            "WFWorkflowActionParameters": {
                "UUID": CAPTURE_MKDIR_UUID,
                "WFFilePath": FALLBACK_SUBDIR,
                "WFFolder": SHORTCUTS_ROOT_FOLDER,
            },
        },
        # 6. Save BEFORE SSH so offline SSH errors never lose the recording
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.documentpicker.save",
            "WFWorkflowActionParameters": {
                "UUID": CAPTURE_SAVE_UUID,
                "WFAskWhereToSave": False,
                "WFFileDestinationPath": f"{FALLBACK_SUBDIR}/",
                "WFFolder": SHORTCUTS_ROOT_FOLDER,
                "WFInput": action_output_attachment(
                    CAPTURE_RENAME_UUID, "Renamed Item"
                ),
                "WFSaveFileOverwrite": False,
            },
        },
        # 7. Run Script Over SSH: "m4a <ISO8601>"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.runsshscript",
            "WFWorkflowActionParameters": {
                "UUID": CAPTURE_SSH_UUID,
                "WFInput": action_output_attachment(
                    CAPTURE_SAVE_UUID, "Saved File"
                ),
                "WFSSHAuthenticationType": "SSH Key",
                "WFSSHHost": "",
                "WFSSHPort": DEFAULT_SSH_PORT,
                "WFSSHScript": text_token_string(
                    [
                        f"{AUDIO_SCRIPT_ARG} ",
                        action_output_value(CAPTURE_ISO_UUID, "Formatted Date"),
                    ]
                ),
                "WFSSHUser": DEFAULT_SSH_USER,
            },
        },
        # 8. Strictly require reply to BEGIN WITH "SAVED_OK_ENCRYPTED"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": CAPTURE_IF_GROUP,
                "WFCondition": 8,  # begins with
                "WFConditionalActionString": SUCCESS_PREFIX,
                "WFControlFlowMode": 0,  # If
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(
                        CAPTURE_SSH_UUID, "Shell Script Result", coerce_to_text=True
                    ),
                },
            },
        },
        # 9. Delete the local copy only after confirmed encrypted server receipt
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.file.delete",
            "WFWorkflowActionParameters": {
                "UUID": CAPTURE_DELETE_UUID,
                "WFDeleteImmediatelyDelete": True,
                "WFInput": action_output_attachment(
                    CAPTURE_SAVE_UUID, "Saved File"
                ),
            },
        },
        # 10. Show Notification with server receipt
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.notification",
            "WFWorkflowActionParameters": {
                "WFNotificationActionBody": text_token_from_output(
                    CAPTURE_SSH_UUID, "Shell Script Result", coerce_to_text=True
                ),
                "WFNotificationActionSound": True,
                "WFNotificationActionTitle": NOTIFICATION_TITLE,
            },
        },
        # 11. Otherwise (server returned non-encrypted / error receipt; keep local copy)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": CAPTURE_IF_GROUP,
                "WFControlFlowMode": 1,  # Otherwise
            },
        },
        # 12. Notify user the recording is safely kept locally
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.notification",
            "WFWorkflowActionParameters": {
                "WFNotificationActionBody": "Upload failed — saved locally for backfill",
                "WFNotificationActionSound": True,
                "WFNotificationActionTitle": NOTIFICATION_TITLE,
            },
        },
        # 13. End If
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": CAPTURE_IF_GROUP,
                "WFControlFlowMode": 2,  # End If
            },
        },
    ]
    return wrap_workflow(
        actions,
        icon_color=4282601983,  # Coral red
        icon_glyph=59746,       # Microphone
    )


def build_backfill_workflow() -> dict[str, Any]:
    """Shortcut B: ThoughtInbox-Backfill (whitelisted multimodal offline retry)."""
    actions: list[dict[str, Any]] = [
        # 0. Locate Shortcuts/thought-inbox folder (no error if not created yet)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.documentpicker.open",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_GETFOLDER_UUID,
                "WFFile": SHORTCUTS_ROOT_FOLDER,
                "WFFileErrorIfNotFound": False,
                "WFGetFilePath": FALLBACK_SUBDIR,
                "WFGetFolderContents": False,
            },
        },
        # 1. If folder exists (has any value)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_EXISTS_GROUP,
                "WFCondition": 100,  # has any value
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(
                        BACKFILL_GETFOLDER_UUID, "File"
                    ),
                },
            },
        },
        # 2. Get Contents of Folder
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.file.getfoldercontents",
            "WFWorkflowActionParameters": {
                "Recursive": False,
                "UUID": BACKFILL_LIST_UUID,
                "WFFolder": action_output_attachment(
                    BACKFILL_GETFOLDER_UUID, "File"
                ),
            },
        },
        # 3. Repeat with Each item in Folder Contents
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_REPEAT_GROUP,
                "WFControlFlowMode": 0,
                "WFInput": action_output_attachment(
                    BACKFILL_LIST_UUID, "Folder Contents"
                ),
            },
        },
        # 4. Detect actual file extension
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.properties.files",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_EXT_UUID,
                "WFContentItemPropertyName": "File Extension",
                "WFInput": variable_attachment("Repeat Item"),
            },
        },
        # 5. Whitelist check (skips subdirectories, extensionless files, images, etc.)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.text.match",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_MATCH_UUID,
                "WFMatchTextCaseSensitive": False,
                "WFMatchTextPattern": ALLOWED_EXT_REGEX,
                "text": text_token_from_output(
                    BACKFILL_EXT_UUID, "File Extension", coerce_to_text=False
                ),
            },
        },
        # 6. Only process items matching the allowed extension whitelist
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_ALLOWED_GROUP,
                "WFCondition": 100,  # has any value
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(
                        BACKFILL_MATCH_UUID, "Matches"
                    ),
                },
            },
        },
        # 7. Read original file creation date
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.properties.files",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_CDATE_UUID,
                "WFContentItemPropertyName": "Creation Date",
                "WFInput": variable_attachment("Repeat Item"),
            },
        },
        # 8. Format Creation Date as ISO 8601 with time (WFTextTokenString)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.format.date",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_FMT_DATE_UUID,
                "WFDate": text_token_from_output(
                    BACKFILL_CDATE_UUID, "Creation Date", coerce_to_text=False
                ),
                "WFDateFormatStyle": "ISO 8601",
                "WFISO8601IncludeTime": True,
            },
        },
        # 9. Run Script Over SSH: "<ext> <ISO8601>"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.runsshscript",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_SSH_UUID,
                "WFInput": variable_attachment("Repeat Item"),
                "WFSSHAuthenticationType": "SSH Key",
                "WFSSHHost": "",
                "WFSSHPort": DEFAULT_SSH_PORT,
                "WFSSHScript": text_token_string(
                    [
                        action_output_value(BACKFILL_EXT_UUID, "File Extension"),
                        " ",
                        action_output_value(BACKFILL_FMT_DATE_UUID, "Formatted Date"),
                    ]
                ),
                "WFSSHUser": DEFAULT_SSH_USER,
            },
        },
        # 10. Strictly require reply to BEGIN WITH "SAVED_OK_ENCRYPTED"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_OK_GROUP,
                "WFCondition": 8,  # begins with
                "WFConditionalActionString": SUCCESS_PREFIX,
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(
                        BACKFILL_SSH_UUID, "Shell Script Result", coerce_to_text=True
                    ),
                },
            },
        },
        # 11. Delete local Repeat Item after confirmed encrypted receipt
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.file.delete",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_DELETE_UUID,
                "WFDeleteImmediatelyDelete": True,
                "WFInput": variable_attachment("Repeat Item"),
            },
        },
        # 12. End If (SAVED_OK_ENCRYPTED)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_OK_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 13. End If (whitelisted extension)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_ALLOWED_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 14. End Repeat
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_REPEAT_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 15. End If (folder exists)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_EXISTS_GROUP,
                "WFControlFlowMode": 2,
            },
        },
    ]
    return wrap_workflow(
        actions,
        icon_color=463140863,   # Blue
        icon_glyph=59771,       # Upload / sync
    )


def build_quicknote_workflow() -> dict[str, Any]:
    """Shortcut C: ThoughtInbox-QuickNote (save-first zero-loss typed note)."""
    actions: list[dict[str, Any]] = [
        # 0. Ask for multi-line text input
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.ask",
            "WFWorkflowActionParameters": {
                "ShowWhenRun": True,
                "UUID": QUICKNOTE_ASK_UUID,
                "WFAllowsMultilineText": True,
                "WFAskActionPrompt": "Quick thought for Thought Inbox",
                "WFInputType": "Text",
            },
        },
        # 1. Strip whitespace & U+FFFC so blank/whitespace-only inputs are skipped
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.text.replace",
            "WFWorkflowActionParameters": {
                "UUID": QUICKNOTE_STRIP_UUID,
                "WFInput": text_token_from_output(
                    QUICKNOTE_ASK_UUID, "Provided Input", coerce_to_text=False
                ),
                "WFReplaceTextCaseSensitive": False,
                "WFReplaceTextFind": BLANK_OR_ATTACHMENT_REGEX,
                "WFReplaceTextRegularExpression": True,
                "WFReplaceTextReplace": "",
            },
        },
        # 2. Count remaining characters (reliable even when string object is "")
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.count",
            "WFWorkflowActionParameters": {
                "Input": action_output_attachment(
                    QUICKNOTE_STRIP_UUID, "Updated Text"
                ),
                "UUID": QUICKNOTE_CHARCOUNT_UUID,
                "WFCountType": "Characters",
            },
        },
        # 3. Proceed only if Count > 0
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": QUICKNOTE_NONEMPTY_GROUP,
                "WFCondition": 2,  # is greater than
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(
                        QUICKNOTE_CHARCOUNT_UUID, "Count"
                    ),
                },
                "WFNumberValue": "0",
            },
        },
        # 4. Capture Current Date once
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.date",
            "WFWorkflowActionParameters": {
                "UUID": QUICKNOTE_DATE_UUID,
                "WFDateActionMode": "Current Date",
            },
        },
        # 5. Format filename timestamp -> yyyyMMdd'T'HHmmss (WFTextTokenString)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.format.date",
            "WFWorkflowActionParameters": {
                "UUID": QUICKNOTE_FILETS_UUID,
                "WFDate": text_token_from_output(
                    QUICKNOTE_DATE_UUID, "Date", coerce_to_text=False
                ),
                "WFDateFormat": "yyyyMMdd'T'HHmmss",
                "WFDateFormatStyle": "Custom",
            },
        },
        # 6. Format ISO 8601 timestamp with time for ssh-ingest.sh
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.format.date",
            "WFWorkflowActionParameters": {
                "UUID": QUICKNOTE_ISO_UUID,
                "WFDate": text_token_from_output(
                    QUICKNOTE_DATE_UUID, "Date", coerce_to_text=False
                ),
                "WFDateFormatStyle": "ISO 8601",
                "WFISO8601IncludeTime": True,
            },
        },
        # 7. Name the text item "<yyyyMMddTHHmmss>.md"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.setitemname",
            "WFWorkflowActionParameters": {
                "UUID": QUICKNOTE_RENAME_UUID,
                "WFDontIncludeFileExtension": True,
                "WFInput": action_output_attachment(
                    QUICKNOTE_ASK_UUID, "Provided Input"
                ),
                "WFName": text_token_string(
                    [
                        action_output_value(QUICKNOTE_FILETS_UUID, "Formatted Date"),
                        f".{NOTE_SCRIPT_ARG}",
                    ]
                ),
            },
        },
        # 8. Ensure Shortcuts/thought-inbox/ exists (idempotent)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.file.createfolder",
            "WFWorkflowActionParameters": {
                "UUID": QUICKNOTE_MKDIR_UUID,
                "WFFilePath": FALLBACK_SUBDIR,
                "WFFolder": SHORTCUTS_ROOT_FOLDER,
            },
        },
        # 9. Save BEFORE SSH so offline SSH aborts never lose the note
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.documentpicker.save",
            "WFWorkflowActionParameters": {
                "UUID": QUICKNOTE_SAVE_UUID,
                "WFAskWhereToSave": False,
                "WFFileDestinationPath": f"{FALLBACK_SUBDIR}/",
                "WFFolder": SHORTCUTS_ROOT_FOLDER,
                "WFInput": action_output_attachment(
                    QUICKNOTE_RENAME_UUID, "Renamed Item"
                ),
                "WFSaveFileOverwrite": False,
            },
        },
        # 10. Upload saved .md file over SSH forced-command: "md <ISO8601>"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.runsshscript",
            "WFWorkflowActionParameters": {
                "UUID": QUICKNOTE_SSH_UUID,
                "WFInput": action_output_attachment(
                    QUICKNOTE_SAVE_UUID, "Saved File"
                ),
                "WFSSHAuthenticationType": "SSH Key",
                "WFSSHHost": "",
                "WFSSHPort": DEFAULT_SSH_PORT,
                "WFSSHScript": text_token_string(
                    [
                        f"{NOTE_SCRIPT_ARG} ",
                        action_output_value(QUICKNOTE_ISO_UUID, "Formatted Date"),
                    ]
                ),
                "WFSSHUser": DEFAULT_SSH_USER,
            },
        },
        # 11. Strictly require reply to BEGIN WITH "SAVED_OK_ENCRYPTED"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": QUICKNOTE_OK_GROUP,
                "WFCondition": 8,  # begins with
                "WFConditionalActionString": SUCCESS_PREFIX,
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(
                        QUICKNOTE_SSH_UUID, "Shell Script Result", coerce_to_text=True
                    ),
                },
            },
        },
        # 12. Delete local copy only after confirmed encrypted receipt
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.file.delete",
            "WFWorkflowActionParameters": {
                "UUID": QUICKNOTE_DELETE_UUID,
                "WFDeleteImmediatelyDelete": True,
                "WFInput": action_output_attachment(
                    QUICKNOTE_SAVE_UUID, "Saved File"
                ),
            },
        },
        # 13. Show receipt notification
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.notification",
            "WFWorkflowActionParameters": {
                "WFNotificationActionBody": text_token_from_output(
                    QUICKNOTE_SSH_UUID, "Shell Script Result", coerce_to_text=True
                ),
                "WFNotificationActionSound": True,
                "WFNotificationActionTitle": NOTIFICATION_TITLE,
            },
        },
        # 14. Otherwise (server returned non-encrypted / error receipt; keep local copy)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": QUICKNOTE_OK_GROUP,
                "WFControlFlowMode": 1,
            },
        },
        # 15. Offline / failure notification
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.notification",
            "WFWorkflowActionParameters": {
                "WFNotificationActionBody": "Upload failed — note saved locally for backfill",
                "WFNotificationActionSound": True,
                "WFNotificationActionTitle": NOTIFICATION_TITLE,
            },
        },
        # 16. End If (SAVED_OK_ENCRYPTED)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": QUICKNOTE_OK_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 17. End If (non-empty)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": QUICKNOTE_NONEMPTY_GROUP,
                "WFControlFlowMode": 2,
            },
        },
    ]
    return wrap_workflow(
        actions,
        icon_color=4271458815,  # Amber / gold
        icon_glyph=59822,       # Compose / pencil
    )


def build_notessync_workflow() -> dict[str, Any]:
    """Shortcut D: ThoughtInbox-NotesSync (FolderEntity query + Body extraction + strict guards)."""
    note_folder_agg = [
        {
            "PropertyName": "Folder",
            "PropertyUserInfo": {
                "WFLinkEntityContentPropertyUserInfoPropertyIdentifier": "folder"
            },
            "Type": "WFPropertyVariableAggrandizement",
        }
    ]
    note_body_agg = [
        {
            "PropertyName": "Body",
            "PropertyUserInfo": {
                "WFLinkEntityContentPropertyUserInfoPropertyIdentifier": "contents"
            },
            "Type": "WFPropertyVariableAggrandizement",
        }
    ]
    note_creation_date_agg = [
        {
            "PropertyName": "Creation Date",
            "PropertyUserInfo": {
                "WFLinkEntityContentPropertyUserInfoPropertyIdentifier": "creationDate"
            },
            "Type": "WFPropertyVariableAggrandizement",
        }
    ]

    actions: list[dict[str, Any]] = [
        # 0. Expected source folder name safety guard (Import Question)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.gettext",
            "WFWorkflowActionParameters": {
                "UUID": NOTESYNC_FOLDER_TEXT_UUID,
                "WFTextActionText": DEFAULT_NOTES_INBOX_FOLDER,
            },
        },
        # 1. Find Notes filtered by a real FolderEntity (unset "Choose" by default).
        #    Apple's WFLinkNotesFindAction does NOT support Ask Each Time or dynamic
        #    Text variables inside Folder predicates (both fail at runtime with
        #    ActionRowProcessing Code=1), and string predicates degenerate to a
        #    full-library query. Leaving Values empty ({}) fails closed with 0 notes
        #    until the user taps "Choose" once in the editor to pick their source
        #    FolderEntity (e.g. ThoughtInbox).
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.filter.notes",
            "WFWorkflowActionParameters": {
                "UUID": NOTESYNC_FIND_UUID,
                "WFContentItemFilter": {
                    "Value": {
                        "WFActionParameterFilterPrefix": 1,
                        "WFActionParameterFilterTemplates": [
                            {
                                "Operator": 4,  # is
                                "Property": "Folder",
                                "Removable": True,
                                "Values": {},
                            }
                        ],
                    },
                    "WFSerializationType": "WFContentPredicateTableTemplate",
                },
                "WFContentItemSortOrder": "Oldest First",
                "WFContentItemSortProperty": "Creation Date",
            },
        },
        # 2. Repeat with Each note in Notes
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_REPEAT_GROUP,
                "WFControlFlowMode": 0,
                "WFInput": action_output_attachment(NOTESYNC_FIND_UUID, "Notes"),
            },
        },
        # 3. Safety guard #1: verify Note.Folder (as Text) strictly equals ExpectedFolder
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_FOLDER_GUARD_GROUP,
                "WFCondition": 4,  # is
                "WFConditionalActionString": text_token_from_output(
                    NOTESYNC_FOLDER_TEXT_UUID, "Text", coerce_to_text=False
                ),
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": variable_attachment(
                        "Repeat Item",
                        coerce_to_text=True,
                        aggrandizements=note_folder_agg,
                    ),
                },
            },
        },
        # 4. Explicitly extract Note.Body (`contents`) into a shared Text item
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.gettext",
            "WFWorkflowActionParameters": {
                "UUID": NOTESYNC_BODY_UUID,
                "WFTextActionText": text_token_string(
                    [
                        variable_value(
                            "Repeat Item",
                            coerce_to_text=True,
                            aggrandizements=note_body_agg,
                        )
                    ]
                ),
            },
        },
        # 5. Strip whitespace and U+FFFC attachment placeholders to detect real text
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.text.replace",
            "WFWorkflowActionParameters": {
                "UUID": NOTESYNC_STRIP_UUID,
                "WFInput": text_token_from_output(
                    NOTESYNC_BODY_UUID, "Text", coerce_to_text=False
                ),
                "WFReplaceTextCaseSensitive": False,
                "WFReplaceTextFind": BLANK_OR_ATTACHMENT_REGEX,
                "WFReplaceTextRegularExpression": True,
                "WFReplaceTextReplace": "",
            },
        },
        # 6. Count remaining non-blank characters (avoids `has any value` true on "")
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.count",
            "WFWorkflowActionParameters": {
                "Input": action_output_attachment(
                    NOTESYNC_STRIP_UUID, "Updated Text"
                ),
                "UUID": NOTESYNC_CHARCOUNT_UUID,
                "WFCountType": "Characters",
            },
        },
        # 7. Safety guard #2: skip empty, whitespace-only, or attachment-only notes
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_TEXT_GUARD_GROUP,
                "WFCondition": 2,  # is greater than
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(
                        NOTESYNC_CHARCOUNT_UUID, "Count"
                    ),
                },
                "WFNumberValue": "0",
            },
        },
        # 8. Format note's original Creation Date as ISO 8601 with time (WFTextTokenString)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.format.date",
            "WFWorkflowActionParameters": {
                "UUID": NOTESYNC_FMTDATE_UUID,
                "WFDate": text_token_string(
                    [
                        variable_value(
                            "Repeat Item", aggrandizements=note_creation_date_agg
                        )
                    ]
                ),
                "WFDateFormatStyle": "ISO 8601",
                "WFISO8601IncludeTime": True,
            },
        },
        # 9. Upload extracted Note.Body over SSH with "md <ISO8601>"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.runsshscript",
            "WFWorkflowActionParameters": {
                "UUID": NOTESYNC_SSH_UUID,
                "WFInput": action_output_attachment(
                    NOTESYNC_BODY_UUID, "Text"
                ),
                "WFSSHAuthenticationType": "SSH Key",
                "WFSSHHost": "",
                "WFSSHPort": DEFAULT_SSH_PORT,
                "WFSSHScript": text_token_string(
                    [
                        f"{NOTE_SCRIPT_ARG} ",
                        action_output_value(NOTESYNC_FMTDATE_UUID, "Formatted Date"),
                    ]
                ),
                "WFSSHUser": DEFAULT_SSH_USER,
            },
        },
        # 10. Strictly require reply to BEGIN WITH "SAVED_OK_ENCRYPTED"
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_OK_GROUP,
                "WFCondition": 8,  # begins with
                "WFConditionalActionString": SUCCESS_PREFIX,
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(
                        NOTESYNC_SSH_UUID, "Shell Script Result", coerce_to_text=True
                    ),
                },
            },
        },
        # 11. Move synced note to destination folder (configured via Import Question)
        {
            "WFWorkflowActionIdentifier": "com.apple.mobilenotes.MoveNotesToFolderLinkAction",
            "WFWorkflowActionParameters": {
                "UUID": NOTESYNC_MOVE_UUID,
                "entities": variable_attachment("Repeat Item"),
            },
        },
        # 12. Track synced notes for summary notification
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.appendvariable",
            "WFWorkflowActionParameters": {
                "UUID": NOTESYNC_APPEND_VAR_UUID,
                "WFInput": variable_attachment("Repeat Item"),
                "WFVariableName": "SyncedNotes",
            },
        },
        # 13. End If (SAVED_OK_ENCRYPTED)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_OK_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 14. End If (Count > 0 non-blank characters)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_TEXT_GUARD_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 15. End If (Folder safety guard)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_FOLDER_GUARD_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 16. End Repeat
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_REPEAT_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 17. Count synced notes
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.count",
            "WFWorkflowActionParameters": {
                "Input": variable_attachment("SyncedNotes"),
                "UUID": NOTESYNC_COUNT_UUID,
                "WFCountType": "Items",
            },
        },
        # 18. If Count > 0, show summary notification
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_NOTIFY_GROUP,
                "WFCondition": 2,  # is greater than
                "WFControlFlowMode": 0,
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(NOTESYNC_COUNT_UUID, "Count"),
                },
                "WFNumberValue": "0",
            },
        },
        # 19. Show summary notification
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.notification",
            "WFWorkflowActionParameters": {
                "WFNotificationActionBody": text_token_string(
                    [
                        "Synced ",
                        action_output_value(NOTESYNC_COUNT_UUID, "Count"),
                        " note(s) to Thought Inbox",
                    ]
                ),
                "WFNotificationActionSound": True,
                "WFNotificationActionTitle": NOTIFICATION_TITLE,
            },
        },
        # 20. End If (Count > 0)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_NOTIFY_GROUP,
                "WFControlFlowMode": 2,
            },
        },
    ]

    extra_questions = [
        {
            "ActionIndex": find_action_index_by_uuid(actions, NOTESYNC_FOLDER_TEXT_UUID),
            "Category": "Parameter",
            "DefaultValue": DEFAULT_NOTES_INBOX_FOLDER,
            "ParameterKey": "WFTextActionText",
            "Text": f"Expected source Apple Notes folder name (safety check; default: {DEFAULT_NOTES_INBOX_FOLDER})",
        },
        {
            "ActionIndex": find_action_index_by_uuid(actions, NOTESYNC_MOVE_UUID),
            "Category": "Parameter",
            "DefaultValue": "",
            "ParameterKey": "container",
            "Text": "Destination Apple Notes folder for synced notes (e.g. ThoughtInbox-Synced)",
        },
    ]

    return wrap_workflow(
        actions,
        icon_color=431817727,   # Green
        icon_glyph=59751,       # Note / document
        extra_import_questions=extra_questions,
    )


def sign_shortcut(unsigned_path: pathlib.Path, signed_path: pathlib.Path, mode: str) -> None:
    shortcuts_bin = shutil.which("shortcuts")
    if not shortcuts_bin:
        raise RuntimeError(
            "macOS `shortcuts` CLI not found. Run on macOS 12+ to sign, "
            "or pass --unsigned-only to emit raw plist .shortcut files."
        )
    # Sign into a disposable staging path inside a temp dir, then copy bytes
    # into `signed_path` as a fresh inode. On macOS 26+, `siriactionsd` can
    # asynchronously unlink paths passed directly to `shortcuts sign --output`
    # when its internal WFFileRepresentation expires a few minutes later.
    with tempfile.TemporaryDirectory(prefix="thought-inbox-sign-") as sign_tmp:
        staged_out = pathlib.Path(sign_tmp) / signed_path.name
        cmd = [
            shortcuts_bin,
            "sign",
            "--mode",
            mode,
            "--input",
            str(unsigned_path),
            "--output",
            str(staged_out),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            msg = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"`shortcuts sign` failed for {unsigned_path.name}: {msg}")
        payload = staged_out.read_bytes()
    if not payload.startswith(b"AEA1"):
        raise RuntimeError(f"Signed output for {signed_path.name} is not an AEA1 archive")
    tmp_dest = signed_path.with_name(f".{signed_path.name}.tmp")
    tmp_dest.write_bytes(payload)
    tmp_dest.chmod(0o644)
    tmp_dest.replace(signed_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build (and sign on macOS) Apple Shortcuts for thought-inbox."
    )
    default_out = pathlib.Path(__file__).resolve().parent / "dist"
    parser.add_argument(
        "--out-dir",
        type=pathlib.Path,
        default=default_out,
        help=f"Output directory for .shortcut files (default: {default_out})",
    )
    parser.add_argument(
        "--unsigned-only",
        action="store_true",
        help="Write raw binary plist .shortcut files without running `shortcuts sign`.",
    )
    parser.add_argument(
        "--sign-mode",
        choices=("anyone", "people-who-know-me"),
        default="anyone",
        help="Signing mode passed to `shortcuts sign` (default: anyone).",
    )
    args = parser.parse_args(argv)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    workflows = {
        "ThoughtInbox-Capture.shortcut": build_capture_workflow(),
        "ThoughtInbox-Backfill.shortcut": build_backfill_workflow(),
        "ThoughtInbox-QuickNote.shortcut": build_quicknote_workflow(),
        "ThoughtInbox-NotesSync.shortcut": build_notessync_workflow(),
    }

    with tempfile.TemporaryDirectory(prefix="thought-inbox-shortcuts-") as tmp:
        tmp_dir = pathlib.Path(tmp)
        for filename, data in workflows.items():
            target = args.out_dir / filename
            if args.unsigned_only:
                with target.open("wb") as fh:
                    plistlib.dump(data, fh, fmt=plistlib.FMT_BINARY)
                target.chmod(0o644)
                print(f"Wrote unsigned: {target} ({target.stat().st_size} bytes)")
            else:
                unsigned = tmp_dir / filename
                with unsigned.open("wb") as fh:
                    plistlib.dump(data, fh, fmt=plistlib.FMT_BINARY)
                sign_shortcut(unsigned, target, mode=args.sign_mode)
                print(
                    f"Wrote signed ({args.sign_mode}): {target} "
                    f"({target.stat().st_size} bytes)"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
