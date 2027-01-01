"""Terminal progress bar and phase indicator for local LLM `ask` runs."""

from __future__ import annotations

import sys
import threading
import time
from typing import TextIO


def render_bar(percent: float, width: int = 24) -> str:
    """Return an ASCII/Unicode progress bar string for a percentage in [0, 100]."""
    clamped = max(0.0, min(100.0, percent))
    filled = int(round((clamped / 100.0) * width))
    return f"[{'#' * filled}{'-' * (width - filled)}] {clamped:5.1f}%"


class AskProgressTracker:
    """Displays phase progress during data prep, prefill, thinking, and response streaming."""

    def __init__(
        self,
        est_prompt_tokens: int,
        bar_only: bool = False,
        stream: TextIO | None = None,
        update_interval: float = 0.25,
    ) -> None:
        self.est_prompt_tokens = max(1, est_prompt_tokens)
        self.bar_only = bar_only
        self.stream = stream if stream is not None else sys.stderr
        self.update_interval = update_interval
        self.is_tty = bool(getattr(self.stream, "isatty", lambda: False)())

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._started_at = time.monotonic()
        self._phase = "init"
        self._percent = 5.0
        self._thinking_chunks = 0
        self._content_chunks = 0
        self._gen_started_at: float | None = None
        self._first_token_seen = False

    def _draw_line(self, text: str, final: bool = False) -> None:
        if self.is_tty:
            end = "\n" if final else ""
            self.stream.write(f"\r\033[2K{text}{end}")
            self.stream.flush()
        elif final:
            self.stream.write(f"{text}\n")
            self.stream.flush()

    def _set_title(self, text: str) -> None:
        if self.is_tty:
            self.stream.write(f"\033]0;{text}\007")
            self.stream.flush()

    def start_prefill(self) -> None:
        """Start background spinner/bar while Ollama loads the model and prefill runs."""
        with self._lock:
            self._phase = "prefill"
            self._percent = 10.0

        if not self.is_tty:
            self.stream.write(
                f"{render_bar(10.0)} | Reading ~{self.est_prompt_tokens:,} prompt tokens...\n"
            )
            self.stream.flush()
            return

        def _tick() -> None:
            while not self._stop_event.wait(self.update_interval):
                with self._lock:
                    if self._first_token_seen or self._phase != "prefill":
                        break
                    elapsed = time.monotonic() - self._started_at
                    # Smoothly advance from 10% up to 38% during prefill so it never looks frozen.
                    self._percent = min(38.0, 10.0 + 28.0 * (1.0 - 1.0 / (1.0 + elapsed / 12.0)))
                    msg = (
                        f"{render_bar(self._percent)} | "
                        f"Prefilling ~{self.est_prompt_tokens:,} tokens ({elapsed:.1f}s)"
                    )
                    self._draw_line(msg, final=False)
                    self._set_title(f"news-bot ask: {self._percent:.0f}% prefill ({elapsed:.0f}s)")

        self._thread = threading.Thread(target=_tick, daemon=True)
        self._thread.start()

    def on_chunk(self, kind: str, chunk: str) -> None:
        """Advance progress state when a streamed thinking or content token chunk arrives."""
        with self._lock:
            now = time.monotonic()
            if not self._first_token_seen:
                self._first_token_seen = True
                self._gen_started_at = now
                prefill_secs = now - self._started_at
                self._percent = 40.0
                self._draw_line(
                    f"{render_bar(40.0)} | Prompt processed in {prefill_secs:.1f}s",
                    final=True,
                )

            if kind == "thinking":
                self._thinking_chunks += 1
                self._phase = "thinking"
                self._percent = min(68.0, 40.0 + 28.0 * (1.0 - 1.0 / (1.0 + self._thinking_chunks / 250.0)))
            elif kind == "content":
                if self._phase != "content":
                    self._phase = "content"
                self._content_chunks += 1
                self._percent = min(98.0, 68.0 + 30.0 * (1.0 - 1.0 / (1.0 + self._content_chunks / 350.0)))

            total_chunks = self._thinking_chunks + self._content_chunks
            gen_elapsed = max(0.01, now - (self._gen_started_at or now))
            rate = total_chunks / gen_elapsed
            elapsed = now - self._started_at

            if self.bar_only:
                label = "Thinking" if self._phase == "thinking" else "Generating"
                self._draw_line(
                    f"{render_bar(self._percent)} | {label}: {total_chunks} chunks "
                    f"({rate:.1f}/s | {elapsed:.1f}s)",
                    final=False,
                )
            elif total_chunks % 10 == 0:
                self._set_title(
                    f"news-bot ask: {self._percent:.0f}% {self._phase} ({total_chunks} chunks, {elapsed:.0f}s)"
                )

    def finish(
        self,
        prompt_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> None:
        """Stop the background updater and render the final 100% completion bar."""
        self.stop()
        elapsed = time.monotonic() - self._started_at
        gen_elapsed = max(0.01, time.monotonic() - (self._gen_started_at or self._started_at))

        parts = [f"{render_bar(100.0)} | Complete in {elapsed:.1f}s"]
        if prompt_tokens is not None and output_tokens is not None:
            tok_s = output_tokens / gen_elapsed
            parts.append(f"{prompt_tokens:,} in + {output_tokens:,} out ({tok_s:.1f} tok/s)")
        self._draw_line(" | ".join(parts), final=True)
        self._set_title("news-bot ask: 100% complete")

    def stop(self) -> None:
        """Signal the background ticker thread to stop and join briefly."""
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
