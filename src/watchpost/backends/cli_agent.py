"""Pluggable subprocess CLI backend supporting Claude Code, Codex, Gemini CLI, and Antigravity."""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from pathlib import Path

from watchpost.bubbles import extract_sections, normalize_optional_section, split_into_bubbles
from watchpost.models import AgentResult, AutonomyMode, ChannelConfig, TriageMode
from watchpost.security import kill_process_tree

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_META_EVENT_TYPES = {
    "thread.started",
    "turn.started",
    "turn.completed",
    "turn.failed",
    "item.started",
    "item.updated",
    "item.completed",
}
_META_ONLY_KEYS = {"session_id", "thread_id", "conversationId", "conversation_id", "id", "status", "usage"}

CLI_PRESETS: dict[str, dict[str, list[str]]] = {
    "claude_code": {
        "start": ["claude", "-p"],
        "steer": ["claude", "-r", "{ref}", "-p"],
    },
    "codex": {
        "start": ["codex", "exec", "--json", "--skip-git-repo-check"],
        "steer": ["codex", "exec", "resume", "--json", "--skip-git-repo-check", "{ref}"],
    },
    "gemini_cli": {
        "start": ["gemini", "-p"],
        "steer": ["gemini", "-r", "{ref}", "-p"],
    },
    "antigravity_cli": {
        "start": ["antigravity", "--output-format", "json", "-p"],
        "steer": ["antigravity", "--output-format", "json", "--resume", "{ref}", "-p"],
    },
    "antigravity": {
        "start": ["agentapi", "new-conversation", "--"],
        "steer": ["agentapi", "send-message", "--", "{ref}"],
    },
}


class CLIAgentBackend:
    """Runs any external agent CLI as an async subprocess using structured presets or custom commands."""

    def __init__(
        self,
        preset: str = "claude_code",
        *,
        start_cmd: list[str] | None = None,
        steer_cmd: list[str] | None = None,
        timeout_s: float = 120.0,
        sandbox_mode: str = "",
        model: str = "",
    ) -> None:
        if preset not in CLI_PRESETS and (not start_cmd or not steer_cmd):
            raise ValueError(f"Unknown CLI preset: {preset}")
        self.name = preset
        defaults = CLI_PRESETS.get(preset, {"start": [], "steer": []})
        self._start_cmd = list(start_cmd or defaults["start"])
        self._steer_cmd = list(steer_cmd or defaults["steer"])
        self._timeout_s = float(timeout_s)
        self._sandbox_mode = sandbox_mode.strip()
        self._model = model.strip()

    @staticmethod
    def _resolve_write_allowed(channel: ChannelConfig | None, *, approved_go: bool = False) -> bool:
        if channel and channel.autonomy_mode == AutonomyMode.observe:
            return False
        if approved_go:
            return True
        if channel is not None:
            return channel.autonomy_mode.writable
        return False

    def _apply_preset_flags(
        self,
        cmd: list[str],
        *,
        is_steer: bool,
        channel: ChannelConfig | None,
        approved_go: bool,
        model: str = "",
        cwd: Path | None = None,
    ) -> list[str]:
        out = list(cmd)
        write_allowed = self._resolve_write_allowed(channel, approved_go=approved_go)

        high = bool(
            write_allowed and channel and channel.high_privilege
            and cwd and channel._isolated_cwd == cwd.resolve()
        )
        # A preset command may customize the executable and model, but cannot
        # preselect permissions and bypass the host's per-turn decision.
        reserved = {
            "codex": {"-s", "--sandbox", "--yolo", "--dangerously-bypass-approvals-and-sandbox", "--full-auto"},
            "claude_code": {"--permission-mode", "--dangerously-skip-permissions"},
            "gemini_cli": {"--approval-mode", "--yolo", "-y"},
            "antigravity_cli": {"--sandbox"},
        }.get(self.name, set())
        if any(arg.split("=", 1)[0] in reserved or (
            self.name == "codex" and ("sandbox_mode" in arg or arg.startswith("-s"))
        ) for arg in out[1:]):
            raise ValueError("Preset permissions are managed by Watchpost")

        if self.name == "antigravity_cli":
            flags: list[str] = []
            eff_model = model.strip() or self._model
            if eff_model and "--model" not in out and not any(p.startswith("--model=") for p in out):
                flags.extend(["--model", eff_model])
            if not write_allowed and "--sandbox" not in out and not any(p.startswith("--sandbox=") for p in out):
                flags.append("--sandbox")
            if "--dangerously-skip-permissions" not in out:
                flags.append("--dangerously-skip-permissions")
            if flags:
                prompt_flag_idx = next(
                    (i for i, tok in enumerate(out) if tok in {"-p", "--print", "--prompt"}),
                    None,
                )
                if prompt_flag_idx is not None:
                    out = [*out[:prompt_flag_idx], *flags, *out[prompt_flag_idx:]]
                else:
                    out.extend(flags)
            return out

        if self.name == "codex":
            mode = "read-only"
            if high:
                mode = "danger-full-access"
            elif write_allowed and (approved_go or self._sandbox_mode != "read-only"):
                mode = "workspace-write"
            if not is_steer:
                return [*out, "--sandbox", mode]
            idx = out.index("resume") + 1 if "resume" in out else max(0, len(out) - 1)
            return [*out[:idx], "-c", f'sandbox_mode="{mode}"', *out[idx:]]

        if self.name == "claude_code":
            perm = "bypassPermissions" if high else "acceptEdits" if write_allowed else "plan"
            flags = ["--permission-mode", perm]
        elif self.name == "gemini_cli":
            approval = "yolo" if high else "auto_edit" if write_allowed else "plan"
            flags = ["--approval-mode", approval]
        else:
            return out
        idx = out.index("-p") if "-p" in out else len(out)
        return [*out[:idx], *flags, *out[idx:]]

    async def start_thread(
        self,
        title: str,
        prompt: str,
        *,
        cwd: Path,
        model: str = "",
        channel: ChannelConfig | None = None,
    ) -> tuple[str, AgentResult]:
        del title
        cmd = self._apply_preset_flags(
            self._start_cmd,
            is_steer=False,
            cwd=cwd,
            channel=channel,
            approved_go=False,
            model=model,
        )
        cmd.append(prompt)
        stdout, stderr, rc = await self._run(cmd, cwd=cwd)
        if rc != 0:
            msg = (stderr or stdout or f"CLI exited {rc}").strip()[-300:]
            return "", AgentResult(raw_text=msg, error=msg)
        if err := self._extract_error(stdout):
            return "", AgentResult(raw_text=err, error=err)
        ref = self._extract_ref(stdout) or f"{self.name}-{uuid.uuid4().hex[:10]}"
        return ref, self._parse_output(stdout)

    async def steer_thread(
        self,
        backend_thread_ref: str,
        title: str,
        message: str,
        *,
        cwd: Path,
        channel: ChannelConfig | None = None,
        approved_go: bool = False,
    ) -> AgentResult:
        del title
        formatted = [part.format(ref=backend_thread_ref) for part in self._steer_cmd]
        cmd = self._apply_preset_flags(
            formatted,
            is_steer=True,
            cwd=cwd,
            channel=channel,
            approved_go=approved_go,
            model="",
        )
        cmd.append(message)
        stdout, stderr, rc = await self._run(cmd, cwd=cwd)
        if rc != 0:
            msg = (stderr or stdout or f"CLI steer exited {rc}").strip()[-300:]
            return AgentResult(raw_text=msg, error=msg)
        if err := self._extract_error(stdout):
            return AgentResult(raw_text=err, error=err)
        return self._parse_output(stdout)

    async def _run(self, cmd: list[str], *, cwd: Path) -> tuple[str, str, int]:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            env={k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "WATCHPOST_ASSESSOR_"))},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=(os.name == "posix"),
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=self._timeout_s)
        except BaseException:
            await kill_process_tree(proc)
            raise
        return (
            out_b.decode("utf-8", errors="replace").strip(),
            err_b.decode("utf-8", errors="replace").strip(),
            int(proc.returncode or 0),
        )

    @staticmethod
    def _extract_error(stdout: str) -> str:
        decoder = json.JSONDecoder()
        for line in stdout.splitlines():
            idx = line.find("{")
            if idx < 0:
                continue
            try:
                payload, _end = decoder.raw_decode(line[idx:])
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            status = str(payload.get("status") or "").strip().upper()
            err = payload.get("error")
            if status in {"ERROR", "FAILED"}:
                if isinstance(err, str) and err.strip():
                    return err.strip()
                if isinstance(err, dict):
                    msg = str(err.get("message") or "").strip()
                    return msg or json.dumps(err, ensure_ascii=False)
        return ""

    @staticmethod
    def _extract_ref(stdout: str) -> str:
        decoder = json.JSONDecoder()
        for line in stdout.splitlines():
            idx = line.find("{")
            if idx < 0:
                continue
            try:
                payload, _end = decoder.raw_decode(line[idx:])
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                for key in ("session_id", "thread_id", "conversationId", "conversation_id"):
                    val = payload.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        m = _UUID_RE.search(stdout)
        return m.group(0) if m else ""

    @staticmethod
    def _extract_reply_text(stdout: str) -> str:
        structured_msgs: list[str] = []
        prose_lines: list[str] = []
        for line in stdout.splitlines():
            stripped = line.strip()
            if not stripped:
                prose_lines.append("")
                continue
            if stripped.startswith("{"):
                try:
                    payload = json.loads(stripped)
                except json.JSONDecodeError:
                    payload = None
                if isinstance(payload, dict):
                    item = payload.get("item")
                    if (
                        payload.get("type") == "item.completed"
                        and isinstance(item, dict)
                        and item.get("type") == "agent_message"
                        and isinstance(item.get("text"), str)
                    ):
                        structured_msgs.append(item["text"])
                        continue
                    matched_res = False
                    for res_key in ("result", "response"):
                        res_val = payload.get(res_key)
                        if isinstance(res_val, str) and res_val.strip():
                            structured_msgs.append(res_val)
                            matched_res = True
                            break
                    if matched_res:
                        continue
                    if payload.get("type") in _META_EVENT_TYPES or set(payload).issubset(_META_ONLY_KEYS):
                        continue
            prose_lines.append(line)

        if structured_msgs:
            return structured_msgs[-1].strip()
        prose = "\n".join(prose_lines).strip()
        return prose or stdout.strip()

    @classmethod
    def _parse_output(cls, raw_text: str) -> AgentResult:
        extracted = cls._extract_reply_text(raw_text)
        sec = extract_sections(extracted)
        summary = sec.get("summary") or extracted
        att = normalize_optional_section(sec.get("attention", ""))
        reply = normalize_optional_section(sec.get("suggested_reply", ""))
        mode = TriageMode.mode_4_bug if att else TriageMode.mode_1_qa
        return AgentResult(
            raw_text=extracted,
            summary_bubbles=split_into_bubbles(summary, max_bubbles=3),
            suggested_reply=reply,
            needs_attention=att,
            triage_mode=mode,
        )
