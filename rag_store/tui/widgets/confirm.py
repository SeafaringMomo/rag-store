"""The typed-confirmation modal for irreversible actions.

A yes/no dialog is too easy to dismiss by reflex. For a collection drop the
operator has to type the name, which is the difference between "I clicked" and
"I meant this one".
"""
from __future__ import annotations

from typing import Callable

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static


class ConfirmDanger(ModalScreen[bool]):
    """Returns True only when `expect` was typed exactly."""

    BINDINGS = [("escape", "cancel", "取消")]

    def __init__(self, message: str, expect: str,
                 on_confirm: Callable[[], None] | None = None) -> None:
        super().__init__()
        self.message = message
        self.expect = expect
        self._on_confirm = on_confirm

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Static("⚠ 不可恢复的操作", classes="confirm-title")
            yield Static(self.message, classes="confirm-message")
            yield Static(f"请输入 {self.expect!r} 以确认：", classes="confirm-label")
            yield Input(id="confirm-input")
            with Horizontal(id="confirm-buttons"):
                yield Button("取消", id="confirm-cancel")
                yield Button("确认删除", id="confirm-ok", variant="error",
                             disabled=True)

    def on_mount(self) -> None:
        self.query_one("#confirm-input", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.query_one("#confirm-ok", Button).disabled = \
            event.value.strip() != self.expect

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "confirm-cancel":
            self.action_cancel()
        elif event.button.id == "confirm-ok":
            self._finish(True)

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        if not self.query_one("#confirm-ok", Button).disabled:
            self._finish(True)

    def action_cancel(self) -> None:
        self._finish(False)

    def _finish(self, confirmed: bool) -> None:
        if confirmed and self._on_confirm is not None:
            self._on_confirm()
        self.dismiss(confirmed)
