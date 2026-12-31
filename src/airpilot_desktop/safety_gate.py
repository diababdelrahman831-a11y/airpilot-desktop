"""On-device Windows safety gate with hard DENY rules and strict Human-in-the-Loop CONFIRM policy."""

from __future__ import annotations

import re
from typing import Callable

from airpilot_desktop.models import SafetyDecision, SafetyVerdict, UiElement, WindowInfo

_PASSWORD_MANAGER_PROCESSES = frozenset({
    "1password.exe",
    "bitwarden.exe",
    "keepass.exe",
    "keepassxc.exe",
    "dashlane.exe",
    "lastpass.exe",
    "enpass.exe",
    "protonpass.exe",
})

_BANKING_OR_VAULT_HINT = re.compile(
    r"(?i)(1password|bitwarden|keepass|dashlane|lastpass|proton\s*pass|"
    r"bank|cib\b|nbe\b|banque|qnb|hsbc|chase|wellsfargo|paypal|stripe\s*dashboard|"
    r"instapay|fawry|vodafone\s*cash|binance|coinbase|metamask|wallet|"
    r"credit\s*card|debit\s*card|cvv|iban|swift\s*code)"
)

_PASSWORD_FIELD_HINT = re.compile(
    r"(?i)(password|passcode|passphrase|pin\s*code|otp|one[- ]time|2fa|verification\s*code|"
    r"كلمة\s*(?:السر|المرور)|رمز\s*التحقق|الرقم\s*السري|kennwort|passwort)"
)

_DESTRUCTIVE_CMD_HINT = re.compile(
    r"(?i)(rm\s+-rf|del\s+/[sqf]|rmdir\s+/s|remove-item.*-recurse|format\s+[a-z]:|"
    r"diskpart|bcdedit|reg\s+delete|cipher\s+/w|shutdown\s+/[sr]|taskkill\s+/f.*csrss)"
)

_TERMINAL_PROCESSES = frozenset({
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
    "windowsterminal.exe",
    "wt.exe",
    "conhost.exe",
    "mintty.exe",
    "bash.exe",
    "wsl.exe",
})

_EXTERNAL_SEND_HINT = re.compile(
    r"(?i)(?:^|\b)(send|submit|post|publish|reply|forward|tweet|share\s+publicly|email)(?:\b|$)|"
    r"إرسال|ارسل|ابعت|نشر|انشر|رد\s+على|تأكيد\s+الطلب|senden|veröffentlichen"
)

_FILE_DELETE_HINT = re.compile(
    r"(?i)(?:^|\b)(delete|remove|erase|trash|empty\s+recycle|uninstall|permanently\s+delete)(?:\b|$)|"
    r"حذف|احذف|امسح|إزالة|مسح\s+نهائي|löschen|deinstallieren"
)

_PAYMENT_HINT = re.compile(
    r"(?i)(?:^|\b)(pay|checkout|purchase|place\s+order|transfer\s+money|wire|buy\s+now)(?:\b|$)|"
    r"دفع|ادفع|شراء|تأكيد\s+الدفع|تحويل\s+مالي|bezahlen|kaufen"
)

_SENSITIVE_SETTINGS_SECTIONS = frozenset({
    "windowsdefender",
    "defender",
    "security",
    "firewall",
    "privacy",
    "accounts",
    "signinoptions",
    "proxy",
    "vpn",
    "recovery",
    "reset",
    "windowsupdate",
    "developers",
})

_SENSITIVE_WINDOW_HINT = re.compile(
    r"(?i)(windows\s*security|defender|firewall|registry\s*editor|regedit|group\s*policy|"
    r"local\s*security|user\s*account\s*control|credentials|credential\s*manager|disk\s*management|"
    r"windows-sicherheit|registrierungs-editor)"
)


HitlConfirmHandler = Callable[[str, SafetyVerdict], bool]


class SafetyGate:
    """Evaluates every action before execution: hard DENY on secrets/banking, strict HITL CONFIRM on risky actions."""

    def __init__(self, confirm_handler: HitlConfirmHandler | None = None) -> None:
        self._confirm_handler = confirm_handler

    def evaluate(
        self,
        action_type: str,
        window: WindowInfo | None = None,
        target_element: UiElement | None = None,
        target_label: str = "",
        typed_text: str = "",
        command_or_url: str = "",
        settings_section: str = "",
    ) -> SafetyVerdict:
        proc = (window.process_name if window else "").lower()
        title = (window.title if window else "")
        url_hint = (window.url_hint if window else "")
        label = (target_element.label if target_element else "") or target_label
        is_mutating = action_type not in {"read_screen", "list_windows"}

        # 1. HARD DENY: Password fields (IsPassword or password/OTP labels)
        if target_element is not None and target_element.is_password and is_mutating:
            return SafetyVerdict(
                SafetyDecision.DENY,
                "Blocked interaction with password input (UIA IsPassword=true).",
                category="password_field",
            )
        if is_mutating and (
            _PASSWORD_FIELD_HINT.search(label)
            or (action_type in {"type_text", "tap_and_type"} and _PASSWORD_FIELD_HINT.search(title))
        ):
            return SafetyVerdict(
                SafetyDecision.DENY,
                "Blocked interaction with password/OTP/PIN field.",
                category="password_field",
            )

        # 2. HARD DENY: Password managers & banking / financial apps or pages
        if proc in _PASSWORD_MANAGER_PROCESSES:
            return SafetyVerdict(
                SafetyDecision.DENY,
                f"Blocked access to password manager ({proc}).",
                category="password_manager",
            )
        combined_context = f"{proc} {title} {url_hint} {command_or_url}"
        if _BANKING_OR_VAULT_HINT.search(combined_context):
            return SafetyVerdict(
                SafetyDecision.DENY,
                "Blocked access to banking, payment vault, or password manager context.",
                category="banking_or_vault",
            )

        # 3. HARD DENY: Destructive OS/shell commands
        if _DESTRUCTIVE_CMD_HINT.search(f"{typed_text} {command_or_url}"):
            return SafetyVerdict(
                SafetyDecision.DENY,
                "Blocked destructive system command.",
                category="destructive_command",
            )

        # 4. STRICT HITL CONFIRM: Terminal / shell execution
        if action_type == "run_command" or (
            is_mutating and proc in _TERMINAL_PROCESSES and action_type in {"type_text", "tap_and_type", "press_hotkey"}
        ):
            return SafetyVerdict(
                SafetyDecision.CONFIRM,
                "Explicit confirmation required before running terminal/shell commands.",
                category="terminal_command",
            )

        # 5. STRICT HITL CONFIRM: Sensitive Windows settings
        if action_type == "open_settings" and settings_section.strip().lower() in _SENSITIVE_SETTINGS_SECTIONS:
            return SafetyVerdict(
                SafetyDecision.CONFIRM,
                f"Explicit confirmation required before modifying sensitive setting '{settings_section}'.",
                category="sensitive_settings",
            )
        if is_mutating and _SENSITIVE_WINDOW_HINT.search(title):
            return SafetyVerdict(
                SafetyDecision.CONFIRM,
                f"Explicit confirmation required inside sensitive system window '{title}'.",
                category="sensitive_settings",
            )

        # 6. STRICT HITL CONFIRM: File deletion / uninstall
        if action_type in {"delete_file", "remove_file"} or (is_mutating and _FILE_DELETE_HINT.search(label)):
            return SafetyVerdict(
                SafetyDecision.CONFIRM,
                f"Explicit confirmation required before deleting/removing ('{label or action_type}').",
                category="file_delete",
            )

        # 7. STRICT HITL CONFIRM: External send / post / publish / email / messaging
        if action_type in {"send_email", "send_message", "post_public"} or (
            is_mutating and _EXTERNAL_SEND_HINT.search(label)
        ):
            return SafetyVerdict(
                SafetyDecision.CONFIRM,
                f"Explicit confirmation required before external send/post ('{label or action_type}').",
                category="external_send",
            )

        # 8. STRICT HITL CONFIRM: Payments / purchases
        if is_mutating and _PAYMENT_HINT.search(label):
            return SafetyVerdict(
                SafetyDecision.CONFIRM,
                f"Explicit confirmation required before payment/purchase ('{label}').",
                category="payment",
            )

        return SafetyVerdict(SafetyDecision.ALLOW, "Safe local action.", category="safe")

    def enforce(self, summary: str, verdict: SafetyVerdict) -> tuple[bool, str]:
        """Enforce verdict. CONFIRM fails closed if no HITL confirmation handler approves."""
        if verdict.decision == SafetyDecision.ALLOW:
            return True, ""
        if verdict.decision == SafetyDecision.DENY:
            return False, f"DENIED:{verdict.category}:{verdict.reason}"
        if self._confirm_handler is None:
            return False, f"CONFIRMATION_REQUIRED:{verdict.category}:{verdict.reason}"
        approved = bool(self._confirm_handler(summary, verdict))
        if not approved:
            return False, f"USER_DECLINED:{verdict.category}:{verdict.reason}"
        return True, ""
