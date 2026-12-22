#!/usr/bin/env python3
"""Build (and optionally sign on macOS) Apple Shortcuts for thought-inbox.

By default generates four QA-hardened, self-contained shortcuts with interactive Import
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
  # iCloud Drive only, or use --mode all for both sets:
  python3 ios/build_shortcuts.py --mode icloud

  # On macOS (builds and signs for anyone via Apple's `shortcuts sign`):
  python3 ios/build_shortcuts.py

  # On Linux / CI or for auditing raw plist output without signing:
  python3 ios/build_shortcuts.py --unsigned-only
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import pathlib
import plistlib
import re
import secrets
import shutil
import stat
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
BACKFILL_COUNT_UUID = "B1000001-0000-4000-8000-00000000000D"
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
DISALLOWED_EXT_REGEX = r"\A(?!(?:m4a|mp3|wav|aac|caf|ogg|opus|flac|md|txt)\z)[\s\S]*\z"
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
            "Text": "Required: enter the VPS hostname or IP only (no ssh://, user or port).",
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
    icloud_prefix: str | None = None,
    extra_import_questions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if icloud_prefix:
        # Shared actions retain their suffixes, including nested magic variables.
        def namespace_ids(value: Any) -> None:
            if isinstance(value, list):
                for item in value:
                    namespace_ids(item)
            elif isinstance(value, dict):
                for key, item in value.items():
                    if key in ("UUID", "OutputUUID", "GroupingIdentifier"):
                        value[key] = icloud_prefix + item[8:]
                    else:
                        namespace_ids(item)

        namespace_ids(actions)
        questions = []
    else:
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


def save_actions(
    source_id: str, source_name: str, timestamp_id: str, extension: str,
    rename_id: str, mkdir_id: str, save_id: str,
) -> list[dict[str, Any]]:
    """Save the original input, never the stripped text used for validation."""
    return [
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.setitemname",
            "WFWorkflowActionParameters": {
                "UUID": rename_id,
                "WFDontIncludeFileExtension": True,
                "WFInput": action_output_attachment(source_id, source_name),
                "WFName": text_token_string(
                    [
                        action_output_value(timestamp_id, "Formatted Date"),
                        f".{extension}",
                    ]
                ),
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.file.createfolder",
            "WFWorkflowActionParameters": {
                "UUID": mkdir_id,
                "WFFilePath": FALLBACK_SUBDIR,
                "WFFolder": SHORTCUTS_ROOT_FOLDER,
            },
        },
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.documentpicker.save",
            "WFWorkflowActionParameters": {
                "UUID": save_id,
                "WFAskWhereToSave": False,
                "WFFileDestinationPath": f"{FALLBACK_SUBDIR}/",
                "WFFolder": SHORTCUTS_ROOT_FOLDER,
                "WFInput": action_output_attachment(
                    rename_id, "Renamed Item"
                ),
                "WFSaveFileOverwrite": False,
            },
        },
    ]


def saved_notification(message: str) -> dict[str, Any]:
    return {
        "WFWorkflowActionIdentifier": "is.workflow.actions.notification",
        "WFWorkflowActionParameters": {
            "WFNotificationActionBody": message,
            "WFNotificationActionSound": True,
            "WFNotificationActionTitle": NOTIFICATION_TITLE,
        },
    }


def build_capture_workflow(*, icloud: bool = False) -> dict[str, Any]:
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
    ]
    upload_date = [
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
    ]
    if not icloud:
        actions.extend(upload_date)
    actions.extend(save_actions(
        CAPTURE_RECORD_UUID, "Recorded Audio", CAPTURE_FILETS_UUID, AUDIO_SCRIPT_ARG,
        CAPTURE_RENAME_UUID, CAPTURE_MKDIR_UUID, CAPTURE_SAVE_UUID,
    ))
    upload = [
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
    actions.extend([saved_notification("Saved to iCloud Thought Inbox")] if icloud else upload)
    return wrap_workflow(
        actions,
        icloud_prefix="E1000001" if icloud else None,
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
        # 5. Clear unsupported extensions without invoking the Match Text intent.
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.text.replace",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_MATCH_UUID,
                "WFInput": text_token_from_output(
                    BACKFILL_EXT_UUID, "File Extension", coerce_to_text=False
                ),
                "WFReplaceTextFind": DISALLOWED_EXT_REGEX,
                "WFReplaceTextReplace": "",
                "WFReplaceTextCaseSensitive": False,
                "WFReplaceTextRegularExpression": True,
            },
        },
        # 6. Count remaining characters
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.count",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_COUNT_UUID,
                "Input": action_output_attachment(BACKFILL_MATCH_UUID, "Updated Text"),
                "WFCountType": "Characters",
            },
        },
        # 7. Only process nonempty, allowed extensions
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_ALLOWED_GROUP,
                "WFCondition": 2,  # is greater than
                "WFControlFlowMode": 0,
                "WFNumberValue": "0",
                "WFInput": {
                    "Type": "Variable",
                    "Variable": action_output_attachment(BACKFILL_COUNT_UUID, "Count"),
                },
            },
        },
        # 8. Read original file creation date
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.properties.files",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_CDATE_UUID,
                "WFContentItemPropertyName": "Creation Date",
                "WFInput": variable_attachment("Repeat Item"),
            },
        },
        # 9. Format Creation Date as ISO 8601 with time (WFTextTokenString)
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
        # 10. Run Script Over SSH: "<ext> <ISO8601>"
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
        # 11. Strictly require reply to BEGIN WITH "SAVED_OK_ENCRYPTED"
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
        # 12. Delete local Repeat Item after confirmed encrypted receipt
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.file.delete",
            "WFWorkflowActionParameters": {
                "UUID": BACKFILL_DELETE_UUID,
                "WFDeleteImmediatelyDelete": True,
                "WFInput": variable_attachment("Repeat Item"),
            },
        },
        # 13. End If (SAVED_OK_ENCRYPTED)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_OK_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 14. End If (whitelisted extension)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_ALLOWED_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 15. End Repeat
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.repeat.each",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": BACKFILL_REPEAT_GROUP,
                "WFControlFlowMode": 2,
            },
        },
        # 16. End If (folder exists)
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


def build_quicknote_workflow(*, icloud: bool = False) -> dict[str, Any]:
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
    ]
    upload_date = [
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
    ]
    if not icloud:
        actions.extend(upload_date)
    actions.extend(save_actions(
        QUICKNOTE_ASK_UUID, "Provided Input", QUICKNOTE_FILETS_UUID, NOTE_SCRIPT_ARG,
        QUICKNOTE_RENAME_UUID, QUICKNOTE_MKDIR_UUID, QUICKNOTE_SAVE_UUID,
    ))
    upload = [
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
    ]
    end_guard = [
        # 17. End If (non-empty)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": QUICKNOTE_NONEMPTY_GROUP,
                "WFControlFlowMode": 2,
            },
        },
    ]
    actions.extend([saved_notification("Note saved to iCloud Thought Inbox")] if icloud else upload)
    actions.extend(end_guard)
    return wrap_workflow(
        actions,
        icloud_prefix="F1000001" if icloud else None,
        icon_color=4271458815,  # Amber / gold
        icon_glyph=59822,       # Compose / pencil
    )


def build_notessync_workflow(*, icloud: bool = False) -> dict[str, Any]:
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

    date_format = (
        {"WFDateFormatStyle": "Custom", "WFDateFormat": "yyyyMMdd'T'HHmmss"}
        if icloud else {"WFDateFormatStyle": "ISO 8601", "WFISO8601IncludeTime": True}
    )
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
        # 8. Format the original Creation Date for the filename or SSH upload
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
                **date_format,
            },
        },
    ]
    if icloud:
        actions.extend(save_actions(
            NOTESYNC_BODY_UUID, "Text", NOTESYNC_FMTDATE_UUID, NOTE_SCRIPT_ARG,
            "A2000001-0000-4000-8000-000000000010",
            "A2000001-0000-4000-8000-000000000011",
            "A2000001-0000-4000-8000-000000000012",
        ))
    upload = [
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
    ]
    if not icloud:
        actions.extend(upload)
    actions.extend([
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
    ])
    end_upload_guard = [
        # 13. End If (SAVED_OK_ENCRYPTED)
        {
            "WFWorkflowActionIdentifier": "is.workflow.actions.conditional",
            "WFWorkflowActionParameters": {
                "GroupingIdentifier": NOTESYNC_OK_GROUP,
                "WFControlFlowMode": 2,
            },
        },
    ]
    if not icloud:
        actions.extend(end_upload_guard)
    actions.extend([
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
                        " note(s) to iCloud Thought Inbox" if icloud else " note(s) to Thought Inbox",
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
    ])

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
            "ParameterKey": "container",
            "Text": "Destination Apple Notes folder for synced notes (e.g. ThoughtInbox-Synced)",
        },
    ]

    return wrap_workflow(
        actions,
        icon_color=431817727,   # Green
        icon_glyph=59751,       # Note / document
        extra_import_questions=extra_questions,
        icloud_prefix="A2000001" if icloud else None,
    )


def is_inside_protected_dir(path: pathlib.Path, protected: pathlib.Path) -> bool:
    protected = protected.resolve()
    protected_exists = protected.exists()
    # normcase alone does not fold case on macOS, even on case-insensitive APFS.
    protected_name = os.path.normcase(protected).casefold()
    for candidate in (path, path.resolve(strict=False)):
        for ancestor in (candidate, *candidate.parents):
            if protected_exists and ancestor.exists() and os.path.samefile(ancestor, protected):
                return True
            if os.path.normcase(ancestor.absolute()).casefold() == protected_name:
                return True
    return False


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def pinned_inside_protected_dir(out_dir_fd: int, protected: pathlib.Path) -> bool:
    try:
        protected_stat = os.stat(protected)
    except FileNotFoundError:
        return False
    # samestat compares (st_dev, st_ino). Walk the pinned tree independently
    # of the path, whose ancestors could have changed during open.
    cur = os.dup(out_dir_fd)
    try:
        while True:
            current = os.fstat(cur)
            if os.path.samestat(current, protected_stat):
                return True
            parent = os.open("..", DIR_FLAGS, dir_fd=cur)
            os.close(cur)
            cur = parent
            if os.path.samestat(current, os.fstat(cur)):
                return False
    finally:
        os.close(cur)


def reject_symlink(out_dir_fd: int, filename: str) -> None:
    try:
        entry = os.lstat(filename, dir_fd=out_dir_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(entry.st_mode):
        raise ValueError(f"Refusing to overwrite symlink: {filename}")


def write_output(out_dir_fd: int, filename: str, payload: bytes) -> None:
    reject_symlink(out_dir_fd, filename)
    tmp_name = f".{filename}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o644, dir_fd=out_dir_fd)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            os.fchmod(fh.fileno(), 0o644)
        reject_symlink(out_dir_fd, filename)
        os.replace(tmp_name, filename, src_dir_fd=out_dir_fd, dst_dir_fd=out_dir_fd)
    except BaseException:
        try:
            os.unlink(tmp_name, dir_fd=out_dir_fd)
        except FileNotFoundError:
            pass
        raise


def sign_shortcut(unsigned_path: pathlib.Path, mode: str) -> bytes:
    shortcuts_bin = shutil.which("shortcuts")
    if not shortcuts_bin:
        raise RuntimeError(
            "macOS `shortcuts` CLI not found. Run on macOS 12+ to sign, "
            "or pass --unsigned-only to emit raw plist .shortcut files."
        )
    # Sign into a disposable staging path inside a temp dir, then copy bytes
    # into a fresh output inode. On macOS 26+, `siriactionsd` can
    # asynchronously unlink paths passed directly to `shortcuts sign --output`
    # when its internal WFFileRepresentation expires a few minutes later.
    with tempfile.TemporaryDirectory(prefix="thought-inbox-sign-") as sign_tmp:
        staged_out = pathlib.Path(sign_tmp) / unsigned_path.name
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
        raise RuntimeError(f"Signed output for {unsigned_path.name} is not an AEA1 archive")
    return payload


def ssh_host(value: str) -> str:
    # Supplying --host removes the import question. ActionKit builds ssh://<host>
    # for its permission check, so an empty value fails before connecting.
    # ipaddress accepts scoped IPv6 literals, but SSH hosts must omit zone IDs.
    if "%" in value:
        raise argparse.ArgumentTypeError("SSH host cannot contain % or an IPv6 zone ID")

    bracketed = value.startswith("[") and value.endswith("]")
    try:
        address = ipaddress.ip_address(value[1:-1] if bracketed else value)
    except ValueError:
        if 1 <= len(value) <= 253 and all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in value.split(".")
        ):
            return value
    else:
        if not bracketed or address.version == 6:
            return value

    raise argparse.ArgumentTypeError(
        "Enter a hostname, IPv4 address or IPv6 address without a user or port"
    )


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
    parser.add_argument("--mode", choices=("vps", "icloud", "all"), default="vps")
    parser.add_argument("--host", type=ssh_host, help="Pre-fill VPS SSH host")
    parser.add_argument("--port", type=int, help="Pre-fill VPS SSH port")
    parser.add_argument("--user", help="Pre-fill VPS SSH username")
    args = parser.parse_args(argv)
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be in 1..65535")
    personalized = any(v is not None for v in (args.host, args.port, args.user))

    refusal = (
        "Refusing to write pre-filled SSH parameters into ios/dist/; "
        "pass an explicit --out-dir outside the repo (e.g. /tmp/ti-setup)."
    )
    if personalized and is_inside_protected_dir(args.out_dir, default_out):
        parser.error(refusal)
    try:
        args.out_dir.mkdir(parents=True)
    except FileExistsError:
        pass  # O_NOFOLLOW | O_DIRECTORY validates the existing entry.
    try:
        out_dir_fd = os.open(args.out_dir, DIR_FLAGS)
    except OSError as exc:
        parser.error(f"Refusing unsafe or inaccessible output directory: {exc}")
    try:
        if personalized and (
            pinned_inside_protected_dir(out_dir_fd, default_out)
            or is_inside_protected_dir(args.out_dir, default_out)
        ):
            parser.error(refusal)
        return build_outputs(args, out_dir_fd, default_out if personalized else None)
    except ValueError as exc:
        parser.error(str(exc))
    finally:
        os.close(out_dir_fd)


def build_outputs(args: argparse.Namespace, out_dir_fd: int,
                  protected: pathlib.Path | None) -> int:
    builders = {
        "Capture": build_capture_workflow,
        "Backfill": build_backfill_workflow,
        "QuickNote": build_quicknote_workflow,
        "NotesSync": build_notessync_workflow,
    }
    workflows = {}
    if args.mode in ("vps", "all"):
        values = {"WFSSHHost": args.host, "WFSSHPort": args.port, "WFSSHUser": args.user}
        for name, build in builders.items():
            workflow = build()
            remaining = []
            for question in workflow["WFWorkflowImportQuestions"]:
                key = question["ParameterKey"]
                if values.get(key) is None:
                    remaining.append(question)
                else:
                    action = workflow["WFWorkflowActions"][question["ActionIndex"]]
                    action["WFWorkflowActionParameters"][key] = str(values[key])
            workflow["WFWorkflowImportQuestions"] = remaining
            workflows[f"ThoughtInbox-{name}.shortcut"] = workflow
    if args.mode in ("icloud", "all"):
        for name, build in builders.items():
            if name != "Backfill":
                workflows[f"ThoughtInbox-{name}-iCloud.shortcut"] = build(icloud=True)

    # Validate the entire batch before publishing even the first shortcut.
    for filename in workflows:
        reject_symlink(out_dir_fd, filename)
        # Keep refusing symlinks at the former predictable staging name.
        reject_symlink(out_dir_fd, f".{filename}.tmp")

    with tempfile.TemporaryDirectory(prefix="thought-inbox-shortcuts-") as tmp:
        tmp_dir = pathlib.Path(tmp)
        for filename, data in workflows.items():
            if args.unsigned_only:
                payload = plistlib.dumps(data, fmt=plistlib.FMT_BINARY)
                label = "unsigned"
            else:
                unsigned = tmp_dir / filename
                if protected is not None and is_inside_protected_dir(unsigned, protected):
                    raise ValueError("Refusing to stage personalized output in ios/dist/")
                with unsigned.open("xb") as fh:
                    plistlib.dump(data, fh, fmt=plistlib.FMT_BINARY)
                payload = sign_shortcut(unsigned, mode=args.sign_mode)
                label = f"signed ({args.sign_mode})"
            write_output(out_dir_fd, filename, payload)
            print(f"Wrote {label}: {args.out_dir / filename} ({len(payload)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
