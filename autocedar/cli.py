"""Command-line entry point for AutoCedar and the v1 harness."""

from __future__ import annotations

import argparse
import datetime
import getpass
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

from autocedar import __version__
from autocedar.api_key import (
    format_api_key_validation_error,
    mask_api_key_for_display,
    normalize_anthropic_api_key,
    validate_anthropic_api_key,
)
from autocedar.env import (
    ANTHROPIC_API_KEY,
    is_real_anthropic_api_key,
    load_dotenv,
    remove_dotenv_value,
    write_dotenv_value,
)
from autocedar.harness_adapter import make_harness_synthesizer
from autocedar.llm import (
    ANTHROPIC_API_KEY_VALIDATION_MODEL,
    DEFAULT_EFFORT,
    LLMClient,
)
from autocedar.pipeline import DEFAULT_MAX_PROPERTY_PROPOSALS, MAP_ROUNDS, author as author_pipeline
from autocedar.progress import format_property_progress
from autocedar.property_atomizer import propose_property_atom
from autocedar.schema_atomizer import propose_schema_atoms
from autocedar.model_review import ModelReviewer
from autocedar.ui.terminal import interactive_review_loop
from autocedar.providers import (
    AuthStore,
    CANONICAL_PROVIDER_IDS,
    ProviderOptions,
    SessionOverrides,
    SettingsStore,
    canonical_provider_id,
    get_provider_definition,
    resolve_api_key,
    resolve_provider_config,
)


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv()
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        from autocedar.tui import run_tui

        _prompt_for_missing_api_key(allow_skip=True)
        return run_tui()
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autocedar",
        description="Human-in-the-loop Cedar policy authoring and verification.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    version_p = sub.add_parser(
        "version",
        help="Print the installed AutoCedar version.",
    )
    version_p.set_defaults(func=_cmd_version)

    tui_p = sub.add_parser(
        "tui",
        help="Open the interactive AutoCedar shell.",
    )
    tui_p.set_defaults(func=_cmd_tui)

    doctor_p = sub.add_parser(
        "doctor",
        help="Check provider authentication, Cedar SymCC, and CVC5 setup.",
    )
    doctor_p.add_argument(
        "--no-live-symcc",
        action="store_true",
        help="Skip the live SymCC smoke test.",
    )
    doctor_p.set_defaults(func=_cmd_doctor)

    setup_p = sub.add_parser(
        "setup",
        help="Install or print install steps for Cedar CLI and CVC5.",
    )
    setup_p.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Run available install commands without prompting.",
    )
    setup_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Only print the detected setup plan.",
    )
    setup_p.add_argument(
        "--skip-cedar",
        action="store_true",
        help="Do not install or check Cedar CLI.",
    )
    setup_p.add_argument(
        "--skip-cvc5",
        action="store_true",
        help="Do not install or check CVC5.",
    )
    setup_p.set_defaults(func=_cmd_setup)

    config_p = sub.add_parser(
        "config",
        help="Show or persist provider, model, effort, and endpoint settings.",
    )
    config_p.add_argument(
        "--provider",
        choices=CANONICAL_PROVIDER_IDS,
        help="Set the default provider and select which provider to configure.",
    )
    config_p.add_argument("--model", help="Save the model for the selected provider.")
    config_p.add_argument(
        "--effort",
        choices=["low", "medium", "high", "max"],
        help="Save the reasoning effort for the selected provider.",
    )
    config_p.add_argument(
        "--endpoint",
        help="Save an OpenAI-compatible endpoint for the local provider.",
    )
    config_p.set_defaults(func=_cmd_config)

    auth_p = sub.add_parser(
        "auth",
        help="Inspect, add, or remove authentication for a provider.",
    )
    auth_sub = auth_p.add_subparsers(dest="auth_action", required=True)
    auth_status_p = auth_sub.add_parser("status", help="Show provider authentication status.")
    auth_status_p.add_argument("provider", nargs="?", choices=CANONICAL_PROVIDER_IDS)
    auth_status_p.set_defaults(func=_cmd_auth_status)
    auth_login_p = auth_sub.add_parser("login", help="Authenticate the selected provider.")
    auth_login_p.add_argument("provider", nargs="?", choices=CANONICAL_PROVIDER_IDS)
    auth_login_p.add_argument(
        "--api-key",
        help="API key for anthropic, openai, or local; omit to enter it securely.",
    )
    auth_login_p.set_defaults(func=_cmd_auth_login)
    auth_logout_p = auth_sub.add_parser("logout", help="Remove provider authentication.")
    auth_logout_p.add_argument("provider", nargs="?", choices=CANONICAL_PROVIDER_IDS)
    auth_logout_p.set_defaults(func=_cmd_auth_logout)

    api_p = sub.add_parser(
        "apikey",
        aliases=["api-key"],
        help="Deprecated alias for `auth login anthropic`.",
    )
    api_p.add_argument(
        "key",
        nargs="?",
        help="Anthropic API key. Omit to enter it securely; use `clear` to remove it.",
    )
    api_p.add_argument(
        "--env",
        type=Path,
        default=None,
        help="Write to this .env path instead of the user-level AutoCedar config.",
    )
    api_p.add_argument(
        "--clear",
        action="store_true",
        help="Remove the saved provider API key.",
    )
    api_p.add_argument(
        "--no-validate",
        action="store_true",
        help="Save the key without making a live Anthropic validation request.",
    )
    api_p.add_argument(
        "--provider",
        choices=["anthropic", "openai", "local"],
        default="anthropic",
        help="API-key provider to configure (default: anthropic).",
    )
    api_p.set_defaults(func=_cmd_apikey)

    author_p = sub.add_parser(
        "author",
        help="Run the HITL authoring pipeline for a prose spec.",
    )
    author_p.add_argument("spec", help="Path to the prose policy specification.")
    author_p.add_argument("--out", required=True, help="Directory for session output.")
    author_p.add_argument("--session-id", default=None, help="Stable session id.")
    author_p.add_argument(
        "--schema",
        default=None,
        help="Use an existing schema and skip Stage 1 atom proposal.",
    )
    author_p.add_argument(
        "--provider",
        choices=CANONICAL_PROVIDER_IDS,
        default=None,
        help="Provider for this run without changing saved settings.",
    )
    author_p.add_argument(
        "--model",
        default=None,
        help="Model for schema/property atomization and Stage 3 synthesis (default: provider default).",
    )
    author_p.add_argument(
        "--effort",
        choices=["low", "medium", "high", "max"],
        default=None,
        help="Adaptive thinking effort for Stage 1/2 atomization (default: provider setting).",
    )
    author_p.add_argument(
        "--model-review",
        dest="model_review",
        action="store_true",
        help=(
            "Review atoms without a person: the model judges each atom against "
            "the requirements. This does not count as human approval."
        ),
    )
    author_p.add_argument(
        "--auto-approve",
        dest="model_review",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    author_p.add_argument(
        "--review-provider",
        choices=CANONICAL_PROVIDER_IDS,
        default=None,
        help="Provider for --model-review (default: the provider that writes the atoms).",
    )
    author_p.add_argument(
        "--review-model",
        default=None,
        help="Model for --model-review (default: the model that writes the atoms).",
    )
    author_p.add_argument(
        "--max-schema-gap-repairs",
        type=int,
        default=None,
        help=(
            "Optional maximum Stage 2 schema-repair loops (default: no cap). "
            "After that the schema is fixed: atoms that need a missing field "
            "are rewritten within the schema, and a requirement that still "
            "cannot be expressed stops the run by name."
        ),
    )
    author_p.add_argument(
        "--max-map-rounds",
        type=int,
        default=MAP_ROUNDS,
        help=(
            f"Maximum intent-map rounds that go back to the mapper (default: {MAP_ROUNDS}). "
            "Objections AutoCedar applies itself do not count. Long or noisy "
            "documents can need more."
        ),
    )
    author_p.add_argument(
        "--noisy",
        action="store_true",
        help=(
            "For documents in which some sentences may not be requirements. The "
            "schema is built once and then fixed, and a requirement that gets no "
            "approved atom is dropped (allowing less, never more) and listed in "
            "stage2/dropped_requirements.json instead of stopping the run."
        ),
    )
    author_p.add_argument(
        "--max-proposals",
        type=int,
        default=DEFAULT_MAX_PROPERTY_PROPOSALS,
        help=(
            f"Maximum Stage 2 proposal and review steps (default: {DEFAULT_MAX_PROPERTY_PROPOSALS}). "
            "--noisy raises it to fit the document."
        ),
    )
    author_p.add_argument(
        "--audit-rounds",
        type=int,
        default=0,
        help=(
            "Feedback rounds after the run (default: 0). Each round sends slice contradictions, "
            "or the findings of a policy audit by a model of another family, back to the writer and "
            "resumes the run; it stops when the audit approves. A last audit reports the final verdict."
        ),
    )
    author_p.add_argument(
        "--parallel",
        type=int,
        default=2,
        help=(
            "Requirements whose conditions are written and reviewed at the same time (default: 2). "
            "A prefetched answer is used only when its question is exactly the one the run asks; 1 turns it off."
        ),
    )
    author_p.add_argument("--audit-provider", choices=CANONICAL_PROVIDER_IDS, default=None,
                     help="Provider of the second reviewer (audit, map settling); default: the other model family.")
    author_p.add_argument("--audit-model", default=None, help="Model of the second reviewer.")
    author_p.add_argument("--audit-effort", choices=["low", "medium", "high", "max"], default=None,
                     help="Reasoning effort of the second reviewer.")
    author_p.set_defaults(func=_cmd_author)

    resume_p = sub.add_parser(
        "resume",
        help="Resume an incomplete AutoCedar authoring session from its logs.",
    )
    resume_p.add_argument("session", help="Prior session directory to resume.")
    resume_p.add_argument("--out", required=True, help="Directory for the resumed session output.")
    resume_p.add_argument("--session-id", default=None, help="Stable resumed session id.")
    resume_p.add_argument(
        "--provider",
        choices=CANONICAL_PROVIDER_IDS,
        default=None,
        help="Provider for this run without changing saved settings.",
    )
    resume_p.add_argument(
        "--model",
        default=None,
        help="Model for continued atomization and Stage 3 synthesis (default: provider default).",
    )
    resume_p.add_argument(
        "--effort",
        choices=["low", "medium", "high", "max"],
        default=None,
        help="Adaptive thinking effort for continued authoring (default: provider setting).",
    )
    resume_p.add_argument(
        "--model-review",
        dest="model_review",
        action="store_true",
        help=(
            "Review newly proposed atoms without a person: the model judges each "
            "atom against the requirements. This does not count as human approval."
        ),
    )
    resume_p.add_argument(
        "--auto-approve",
        dest="model_review",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    resume_p.add_argument(
        "--review-provider",
        choices=CANONICAL_PROVIDER_IDS,
        default=None,
        help="Provider for --model-review (default: the provider that writes the atoms).",
    )
    resume_p.add_argument(
        "--review-model",
        default=None,
        help="Model for --model-review (default: the model that writes the atoms).",
    )
    resume_p.add_argument(
        "--max-schema-gap-repairs",
        type=int,
        default=None,
        help=(
            "Optional maximum Stage 2 schema-repair loops (default: no cap). "
            "After that the schema is fixed: atoms that need a missing field "
            "are rewritten within the schema, and a requirement that still "
            "cannot be expressed stops the run by name."
        ),
    )
    resume_p.add_argument(
        "--max-map-rounds",
        type=int,
        default=MAP_ROUNDS,
        help=(
            f"Maximum intent-map rounds that go back to the mapper (default: {MAP_ROUNDS}). "
            "Objections AutoCedar applies itself do not count. Long or noisy "
            "documents can need more."
        ),
    )
    resume_p.add_argument(
        "--noisy",
        action="store_true",
        help=(
            "For documents in which some sentences may not be requirements. The "
            "schema is built once and then fixed, and a requirement that gets no "
            "approved atom is dropped (allowing less, never more) and listed in "
            "stage2/dropped_requirements.json instead of stopping the run."
        ),
    )
    resume_p.add_argument(
        "--max-proposals",
        type=int,
        default=DEFAULT_MAX_PROPERTY_PROPOSALS,
        help=(
            f"Maximum Stage 2 proposal and review steps (default: {DEFAULT_MAX_PROPERTY_PROPOSALS}). "
            "--noisy raises it to fit the document."
        ),
    )
    resume_p.add_argument(
        "--audit-rounds",
        type=int,
        default=0,
        help=(
            "Feedback rounds after the run (default: 0). Each round sends slice contradictions, "
            "or the findings of a policy audit by a model of another family, back to the writer and "
            "resumes the run; it stops when the audit approves. A last audit reports the final verdict."
        ),
    )
    resume_p.add_argument(
        "--parallel",
        type=int,
        default=2,
        help=(
            "Requirements whose conditions are written and reviewed at the same time (default: 2). "
            "A prefetched answer is used only when its question is exactly the one the run asks; 1 turns it off."
        ),
    )
    resume_p.add_argument("--audit-provider", choices=CANONICAL_PROVIDER_IDS, default=None,
                     help="Provider of the second reviewer (audit, map settling); default: the other model family.")
    resume_p.add_argument("--audit-model", default=None, help="Model of the second reviewer.")
    resume_p.add_argument("--audit-effort", choices=["low", "medium", "high", "max"], default=None,
                     help="Reasoning effort of the second reviewer.")
    resume_p.set_defaults(func=_cmd_resume)

    audit_p = sub.add_parser(
        "audit",
        help="Audit a finished session's policy against its document; write a patched copy to resume.",
    )
    audit_p.add_argument("session", help="Finished session directory to audit.")
    audit_p.add_argument("--out", required=True, help="Directory for the patched session copy (input to resume).")
    audit_p.add_argument("--round", type=int, default=1, help="Audit round number, for the records.")
    audit_p.add_argument("--provider", choices=CANONICAL_PROVIDER_IDS, default=None,
                         help="Provider for the auditor (default: a family other than the session's reviewer).")
    audit_p.add_argument("--model", default=None, help="Model for the auditor.")
    audit_p.add_argument("--effort", choices=["low", "medium", "high", "max"], default=None,
                         help="Reasoning effort for the auditor.")
    audit_p.set_defaults(func=_cmd_audit)

    verify_p = sub.add_parser(
        "verify",
        help="Verify an existing scenario/workspace candidate with cedar symcc.",
    )
    verify_p.add_argument("workspace", help="Directory with schema, candidate, and verification_plan.py.")
    verify_p.set_defaults(func=_cmd_verify)

    mcp_p = sub.add_parser(
        "mcp",
        help="Serve AutoCedar tools to coding agents (Claude Code, Codex) over MCP stdio.",
    )
    mcp_p.set_defaults(func=_cmd_mcp)

    synth_p = sub.add_parser(
        "synthesize",
        help="Run the v1 CEGIS synthesis harness for one or more scenarios.",
    )
    synth_p.add_argument("scenario", nargs="+", help="Scenario directory path(s).")
    synth_p.add_argument(
        "--provider",
        choices=CANONICAL_PROVIDER_IDS,
        default=None,
        help="Provider for this run without changing saved settings.",
    )
    synth_p.add_argument(
        "--model",
        default=None,
        help="Model for both synthesis phases unless a phase-specific model is set.",
    )
    synth_p.add_argument("--out", default="eval_runs", help="Output directory for runs.")
    synth_p.add_argument("--run-id", default=None, help="Run id directory name.")
    synth_p.add_argument(
        "--phase1-model",
        default=None,
        help="Model for reference generation when --gen-references is used.",
    )
    synth_p.add_argument(
        "--phase2-model",
        default=None,
        help="Model for iterative policy synthesis.",
    )
    synth_p.add_argument("--max-iters", type=int, default=None, help="Max CEGIS iterations.")
    synth_p.add_argument(
        "--gen-references",
        action="store_true",
        help="Regenerate verification plan and references before synthesis.",
    )
    synth_p.add_argument(
        "--no-review",
        action="store_true",
        help="Skip Phase 1 reference review.",
    )
    synth_p.set_defaults(func=_cmd_synthesize)

    return parser


def _cmd_version(args: argparse.Namespace) -> int:
    _ = args
    print(f"autocedar {__version__}")
    return 0


def _cmd_tui(args: argparse.Namespace) -> int:
    from autocedar.tui import run_tui

    _prompt_for_missing_api_key(allow_skip=True)
    return run_tui()


def _cmd_doctor(args: argparse.Namespace) -> int:
    from autocedar.doctor import format_doctor_report, run_doctor

    report = run_doctor(live_symcc=not args.no_live_symcc)
    print(format_doctor_report(report))
    return 1 if report.failed else 0


def _cmd_setup(args: argparse.Namespace) -> int:
    from autocedar.setup_tools import (
        build_setup_plan,
        format_setup_plan,
        format_setup_results,
        run_setup_plan,
    )

    plan = build_setup_plan(
        install_cedar=not args.skip_cedar,
        install_cvc5=not args.skip_cvc5,
    )
    print(format_setup_plan(plan))
    if args.dry_run or not plan.needs_install:
        return 1 if plan.blocked else 0
    if plan.blocked:
        return 1
    if not args.yes:
        if not sys.stdin.isatty():
            print("\nRun `autocedar setup --yes` to execute the install commands.")
            return 1
        answer = input("\nRun these install commands now? [y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            print("Cancelled. No changes made.")
            return 1
    results = run_setup_plan(plan)
    print()
    print(format_setup_results(results))
    return 1 if any(step.status == "FAIL" for step in results) else 0


def _cmd_config(args: argparse.Namespace) -> int:
    """Show or persist non-secret provider settings."""

    store = SettingsStore()
    settings = store.load()
    effective = resolve_provider_config(settings=settings)
    provider = canonical_provider_id(args.provider or effective.provider)
    changed = any((args.provider, args.model, args.effort, args.endpoint))
    if args.provider:
        settings = settings.with_default_provider(provider)
    if any((args.model, args.effort, args.endpoint)):
        if args.endpoint and provider != "local":
            raise SystemExit("--endpoint is only supported for --provider local.")
        current = settings.options_for(provider)
        settings = settings.with_provider_options(
            provider,
            ProviderOptions(
                model=args.model or current.model,
                base_url=args.endpoint or current.base_url,
                reasoning_effort=args.effort or current.reasoning_effort,
            ),
        )
    if changed:
        store.save(settings)

    session = SessionOverrides(provider=provider) if args.provider else None
    resolved = resolve_provider_config(session=session, settings=settings)
    print(f"settings: {store.path}")
    print(f"provider: {resolved.provider} ({resolved.source_for('provider')})")
    print(f"model:    {resolved.model} ({resolved.source_for('model')})")
    print(
        "effort:   "
        f"{resolved.reasoning_effort or '(provider default)'} "
        f"({resolved.source_for('reasoning_effort')})",
    )
    print(
        "endpoint: "
        f"{resolved.base_url or '(provider managed)'} "
        f"({resolved.source_for('base_url')})",
    )
    if changed:
        print("Saved non-secret provider settings.")
    return 0


def _cmd_auth_status(args: argparse.Namespace) -> int:
    providers = (
        [canonical_provider_id(args.provider)]
        if args.provider
        else [_selected_provider(None)]
    )
    failed = False
    for provider in providers:
        ready, detail = _provider_auth_status(provider)
        print(f"{provider}: {'ready' if ready else 'not ready'} ({detail})")
        if provider != "local" and not ready:
            failed = True
    return 1 if failed else 0


def _cmd_auth_login(args: argparse.Namespace) -> int:
    provider = _selected_provider(args.provider)
    definition = get_provider_definition(provider)
    if provider in {"codex", "claude-cli"}:
        command = ["codex", "login"] if provider == "codex" else ["claude", "auth", "login"]
        executable = shutil.which(command[0])
        if executable is None:
            raise SystemExit(
                f"{definition.display_name} CLI is not installed or is not on PATH.",
            )
        completed = subprocess.run([executable, *command[1:]], check=False)
        return completed.returncode

    value = (args.api_key or "").strip()
    if not value:
        if not _can_prompt_for_secret():
            raise SystemExit(
                f"No {definition.display_name} API key was provided. Use --api-key or run interactively.",
            )
        value = getpass.getpass(f"Paste {definition.display_name} API key (input hidden): ").strip()
    if not value:
        raise SystemExit("API key cannot be empty.")
    if provider == "anthropic":
        value = normalize_anthropic_api_key(value)
        if not is_real_anthropic_api_key(value):
            raise SystemExit(
                "That does not look like a real Anthropic API key. Paste the full key, "
                "not a placeholder or redacted value.",
            )
        model = ANTHROPIC_API_KEY_VALIDATION_MODEL
        try:
            validate_anthropic_api_key(value, model=model)
        except Exception as exc:
            raise SystemExit(format_api_key_validation_error(exc, model=model)) from exc
    path = AuthStore().path
    AuthStore(path).set_api_key(provider, value)
    print(f"Saved {definition.display_name} API key to {path} ({_mask_secret(value)}).")
    return 0


def _cmd_auth_logout(args: argparse.Namespace) -> int:
    provider = _selected_provider(args.provider)
    definition = get_provider_definition(provider)
    if provider in {"codex", "claude-cli"}:
        command = ["codex", "logout"] if provider == "codex" else ["claude", "auth", "logout"]
        executable = shutil.which(command[0])
        if executable is None:
            raise SystemExit(
                f"{definition.display_name} CLI is not installed or is not on PATH.",
            )
        completed = subprocess.run([executable, *command[1:]], check=False)
        return completed.returncode

    store = AuthStore()
    store.remove_api_key(provider)
    print(f"Removed the saved {definition.display_name} API key from {store.path}.")
    credential = resolve_api_key(provider)
    if credential.api_key:
        print(f"An API key is still active from {credential.source}; unset it there to fully log out.")
    return 0


def _selected_provider(value: str | None) -> str:
    if value:
        return canonical_provider_id(value)
    return resolve_provider_config().provider


def _provider_auth_status(provider: str) -> tuple[bool, str]:
    """Return provider auth state without reading external credential files."""

    canonical = canonical_provider_id(provider)
    if canonical == "codex":
        return _external_auth_status(["codex", "login", "status"], json_output=False)
    if canonical == "claude-cli":
        return _external_auth_status(
            ["claude", "auth", "status", "--json"],
            json_output=True,
        )
    credential = resolve_api_key(canonical)
    if credential.api_key:
        return True, credential.source
    if canonical == "local":
        return True, "API key optional; endpoint authentication is unset"
    return False, "API key unset"


def _external_auth_status(
    command: list[str],
    *,
    json_output: bool,
) -> tuple[bool, str]:
    executable = shutil.which(command[0])
    if executable is None:
        return False, f"{command[0]} CLI not found"
    try:
        completed = subprocess.run(
            [executable, *command[1:]],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    output = (completed.stdout or completed.stderr).strip()
    if completed.returncode != 0:
        return False, _compact_cli_output(output) or "not logged in"
    if json_output:
        try:
            payload = json.loads(completed.stdout)
        except (TypeError, json.JSONDecodeError):
            return False, "CLI returned invalid authentication status"
        if payload.get("loggedIn") is not True:
            return False, "not logged in"
        method = str(payload.get("authMethod") or payload.get("subscriptionType") or "CLI login")
        return True, method
    return True, _compact_cli_output(output) or "CLI login available"


def _compact_cli_output(value: str, *, limit: int = 180) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _mask_secret(value: str) -> str:
    if len(value) <= 10:
        return "[set]"
    return f"{value[:4]}...{value[-4:]}"


def _cmd_apikey(args: argparse.Namespace) -> int:
    provider = canonical_provider_id(getattr(args, "provider", "anthropic"))
    env_key = {
        "anthropic": ANTHROPIC_API_KEY,
        "openai": "OPENAI_API_KEY",
        "local": "AUTOCEDAR_LOCAL_API_KEY",
    }[provider]
    value = (
        normalize_anthropic_api_key(args.key or "")
        if provider == "anthropic"
        else (args.key or "").strip()
    )
    if args.clear or value.lower() in {"clear", "unset", "remove", "delete"}:
        if args.env:
            path = remove_dotenv_value(env_key, env_path=args.env)
        else:
            store = AuthStore()
            store.remove_api_key(provider)
            path = store.path
        print(f"Removed the saved {provider} API key from {path}.")
        return 0

    if not value:
        if not _can_prompt_for_secret():
            raise SystemExit(
                f"The {provider} API key is not configured. Run "
                f"`autocedar auth login {provider}` or rerun from an interactive terminal.",
            )
        entered = getpass.getpass(f"Paste {provider} API key (input hidden): ")
        value = normalize_anthropic_api_key(entered) if provider == "anthropic" else entered.strip()

    if provider == "anthropic" and not is_real_anthropic_api_key(value):
        raise SystemExit(
            "That does not look like a real Anthropic API key. "
            "Run `autocedar apikey` again and paste the full key.",
        )

    if provider == "anthropic" and not args.no_validate:
        model = ANTHROPIC_API_KEY_VALIDATION_MODEL
        try:
            validate_anthropic_api_key(value, model=model)
        except Exception as exc:
            raise SystemExit(format_api_key_validation_error(exc, model=model)) from exc

    if args.env:
        path = write_dotenv_value(env_key, value, env_path=args.env)
    else:
        store = AuthStore()
        try:
            store.set_api_key(provider, value)
        except Exception as exc:
            raise SystemExit(f"Could not save API key: {exc}") from exc
        path = store.path
    masked = mask_api_key_for_display(value) if provider == "anthropic" else _mask_secret(value)
    print(f"Saved {provider} API key to {path} ({masked}).")
    return 0


def _cmd_author(args: argparse.Namespace) -> int:
    config = _command_provider_config(args)
    _require_provider_auth(config.provider)
    spec_path = Path(args.spec)
    if not spec_path.exists():
        raise SystemExit(f"spec not found: {spec_path}")

    model = config.model
    effort = config.reasoning_effort or DEFAULT_EFFORT
    llm = LLMClient(provider=config.provider, model=model, effort=effort)

    spec_text = spec_path.read_text()
    kit = _AuthoringKit(args, config, llm, spec_text)

    result = author_pipeline(
        spec_path=spec_path,
        output_dir=Path(args.out),
        session_id=args.session_id,
        review_atom=kit.reviewer(),
        **author_hooks(llm, model=model, provider=config.provider),
        schema_path_override=args.schema,
        run_incremental_checks=False,
        **kit.pipeline_options(),
    )
    result = kit.feedback(result, Path(args.out))

    completed = _authoring_completed(result)
    print(f"session:   {result.session_dir}")
    if completed:
        print(f"candidate: {result.candidate_path}")
    print(f"approved:  {result.final_user_approved}")
    if result.notes:
        print("notes:")
        for note in result.notes:
            print(f"  - {note}")
    return 0 if completed else 1


def _cmd_audit(args: argparse.Namespace) -> int:
    from autocedar.policy_audit import apply_audit, run_audit

    from autocedar.policy_audit import model_family, other_family_provider, writer_families

    session_dir = Path(args.session)
    if not any((session_dir / d / "candidate.cedar").exists() for d in ("harness_runs/scenario", "scenario")):
        raise SystemExit(f"session has no final policy to audit: {session_dir}")
    families = writer_families(session_dir)
    if args.provider is None and args.model is None:
        # An auditor of the writer's own family shares its blind spots: use the other family.
        other = other_family_provider(families)
        if other is not None:
            args.provider = other
            print(f"audit: the session was reviewed by {', '.join(sorted(families))} models; auditing with provider {other}")
    config = _command_provider_config(args)
    _require_provider_auth(config.provider)
    if model_family(config.provider, config.model or "") in families:
        print(f"audit: warning: the auditor ({config.provider}:{config.model}) is of the same family as the "
              f"session's reviewer; it tends to share the writer's blind spots")
    llm = LLMClient(provider=config.provider, model=config.model,
                    effort=config.reasoning_effort or DEFAULT_EFFORT)
    audit = run_audit(llm, session_dir)
    report = apply_audit(session_dir, audit, Path(args.out), round_number=args.round)
    print(f"audit: {audit.decision} | {audit.reason}")
    for f in report["applied"]:
        print(f"  applied {f['kind']}: {', '.join(f['atom_names']) or f['node_id']} | {f['detail'][:200]}")
    for f in report["not_applied"]:
        print(f"  not applied {f['kind']} ({f['why']}): {f['detail'][:200]}")
    print(f"revoked {len(report['revoked_atoms'])} conditions; reopened {len(report['reopened_source_ids'])} sentences")
    print(f"patched session: {args.out}")
    return 0 if audit.decision == "approve" or report["applied"] else 2


def _cmd_resume(args: argparse.Namespace) -> int:
    config = _command_provider_config(args)
    _require_provider_auth(config.provider)
    session_dir = Path(args.session)
    if not session_dir.exists():
        raise SystemExit(f"session not found: {session_dir}")
    input_files = sorted((session_dir / "input").glob("*"))
    if not input_files:
        raise SystemExit(f"resume session has no input spec under: {session_dir / 'input'}")
    spec_path = input_files[0]

    model = config.model
    effort = config.reasoning_effort or DEFAULT_EFFORT
    llm = LLMClient(provider=config.provider, model=model, effort=effort)
    spec_text = spec_path.read_text()
    kit = _AuthoringKit(args, config, llm, spec_text)

    result = author_pipeline(
        spec_path=spec_path,
        output_dir=Path(args.out),
        session_id=args.session_id,
        review_atom=kit.reviewer(),
        **author_hooks(llm, model=model, provider=config.provider),
        resume_from=session_dir,
        run_incremental_checks=False,
        **kit.pipeline_options(),
    )
    result = kit.feedback(result, Path(args.out))

    completed = _authoring_completed(result)
    print(f"session:   {result.session_dir}")
    if completed:
        print(f"candidate: {result.candidate_path}")
    print(f"approved:  {result.final_user_approved}")
    if result.notes:
        print("notes:")
        for note in result.notes:
            print(f"  - {note}")
    return 0 if completed else 1


def author_hooks(llm: LLMClient, *, model: str | None, provider: str) -> dict:
    """Model-backed callbacks for ``pipeline.author``, shared by every front end.

    The CLI, the TUI-free ``resume`` command, and the MCP server all drive the
    same pipeline; only the atom reviewer differs between them.
    """

    def schema_proposer(text: str):
        return propose_schema_atoms(text, llm)

    def property_proposer(text: str, schema_path: str, prior_atoms, prior_decisions):
        return propose_property_atom(text, schema_path, llm, prior_atoms, prior_decisions)

    def schema_repairer(text: str, rejected_atom, reason: str, prior_atoms):
        _ = prior_atoms
        return llm.propose_alternative_atom(rejected_atom, reason, text)

    def schema_fixer(schema_text: str, cedar_error: str, text: str) -> str:
        return llm.fix_schema(schema_text, cedar_error, text)

    def property_repairer(
        text: str,
        schema_path: str,
        rejected_atom,
        reason: str,
        prior_atoms,
    ):
        schema_text = Path(schema_path).read_text()
        return llm.propose_alternative_property_atom(
            rejected_atom,
            reason,
            text,
            schema_text,
            prior_atoms,
        )

    def property_repair_planner(
        text: str,
        schema_path: str,
        current_atom,
        decision,
        prior_atoms,
        schema_text: str,
        symbolic_log,
    ):
        from autocedar.property_atomizer import plan_property_repair

        return plan_property_repair(
            text, schema_path, current_atom, decision, prior_atoms,
            schema_text, symbolic_log, llm=llm,
        )

    return {
        "map_intent": lambda **kwargs: llm.build_intent_map(**kwargs),
        "propose_schema_atoms": schema_proposer,
        "propose_property_atom": property_proposer,
        "repair_schema_atom": schema_repairer,
        "fix_schema": schema_fixer,
        "plan_property_repair": property_repair_planner,
        "repair_property_atom": property_repairer,
        "synthesize": make_harness_synthesizer(
            phase1_model=model,
            phase2_model=model,
            provider=provider,
            no_review=True,
        ),
    }


def _cmd_mcp(args: argparse.Namespace) -> int:
    _ = args
    from autocedar.mcp_server import serve_stdio

    return serve_stdio()


def _cmd_verify(args: argparse.Namespace) -> int:
    from autocedar.harness.orchestrator import run_verification

    workspace = Path(args.workspace)
    if not workspace.exists():
        raise SystemExit(f"workspace not found: {workspace}")
    candidate = workspace / "candidate.cedar"
    if not candidate.exists():
        raise SystemExit(f"candidate not found: {candidate}")

    vr = run_verification(str(workspace))
    for result in vr.results:
        status = "PASS" if result.passed else "FAIL"
        print(f"{result.check_name}: {status} ({result.check_type})")
        if not result.passed and result.counterexample:
            print(result.counterexample)
    print(f"loss: {vr.loss}")
    return 0 if vr.loss == 0 else 1


def _cmd_synthesize(args: argparse.Namespace) -> int:
    config = _command_provider_config(args)
    _require_provider_auth(config.provider)
    from autocedar.harness.eval_harness import (
        DEFAULT_MODEL,
        DEFAULT_PHASE1_MODEL,
        MAX_ITERATIONS,
        run_scenario,
    )

    run_id = args.run_id or datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ",
    )
    run_dir = Path(args.out) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    shared_model = getattr(args, "model", None) or config.model
    phase1_model = args.phase1_model or shared_model or DEFAULT_PHASE1_MODEL
    phase2_model = args.phase2_model or shared_model or DEFAULT_MODEL
    max_iters = args.max_iters or MAX_ITERATIONS

    results = []
    for scenario in args.scenario:
        result = run_scenario(
            scenario_path=os.path.abspath(scenario),
            run_dir=str(run_dir),
            phase1_model=phase1_model,
            phase2_model=phase2_model,
            provider=config.provider,
            max_iters=max_iters,
            gen_references=args.gen_references,
            no_review=args.no_review,
        )
        results.append(result)

    print("")
    print("summary:")
    for result in results:
        status = "PASS" if result.converged else "FAIL"
        if result.error:
            status = "ERROR"
        print(
            f"  {result.scenario}: {status} "
            f"iters={result.iterations}/{result.max_iterations} "
            f"loss={result.final_loss} cost=${result.estimated_cost_usd:.4f}",
        )
        if result.error:
            print(f"    {result.error}")
    print(f"output: {run_dir}")
    return 0 if all(r.converged for r in results) else 1


def _provider_uses_anthropic_key() -> bool:
    return resolve_provider_config().provider == "anthropic"


def _command_provider_config(args: argparse.Namespace):
    return resolve_provider_config(
        session=SessionOverrides(
            provider=getattr(args, "provider", None),
            model=getattr(args, "model", None),
            reasoning_effort=getattr(args, "effort", None),
        ),
    )


def _review_llm(args: argparse.Namespace, config: Any, llm: LLMClient) -> LLMClient:
    """The model that reviews atoms: the writing model unless --review-* says otherwise."""
    provider = getattr(args, "review_provider", None)
    model = getattr(args, "review_model", None)
    if not provider and not model:
        return llm
    if not _model_review_enabled(args):
        raise SystemExit("--review-provider and --review-model need --model-review.")
    review = resolve_provider_config(
        session=SessionOverrides(
            provider=provider or config.provider,
            model=model,
            reasoning_effort=getattr(args, "effort", None),
        ),
    )
    _require_provider_auth(review.provider)
    return LLMClient(
        provider=review.provider,
        model=review.model,
        effort=review.reasoning_effort or DEFAULT_EFFORT,
    )


class _AuthoringKit:
    """What ``author`` and ``resume`` share: the atom reviewer, the second reviewer, and the feedback rounds."""

    def __init__(self, args: argparse.Namespace, config: Any, llm: LLMClient, spec_text: str) -> None:
        self.args, self.config, self.llm, self.spec_text = args, config, llm, spec_text
        self.review_llm = _review_llm(args, config, llm)
        self._second: LLMClient | None = None
        self._second_failed = False

    def reviewer(self):
        """A fresh atom reviewer: a resumed run must not see conditions approved and then revoked."""
        args, llm, spec_text = self.args, self.llm, self.spec_text
        model_reviewer = ModelReviewer(self.review_llm, spec_text)

        def reviewer(atom):
            if _model_review_enabled(args):
                return model_reviewer(atom)
            reviewed = interactive_review_loop(
                [atom],
                llm=llm,
                spec_text=spec_text,
            )
            return reviewed[0]

        def property_progress(payload):
            print(f"property progress: {format_property_progress(payload)}", flush=True)

        reviewer.property_progress = property_progress  # type: ignore[attr-defined]
        reviewer.schema_ready = model_reviewer.schema_ready  # type: ignore[attr-defined]
        if _model_review_enabled(args):
            # The model reviewer can judge several atoms, or several scopes, in one call.
            reviewer.prefetch = model_reviewer.prefetch  # type: ignore[attr-defined]
            reviewer.answer_permissions_batch = model_reviewer.answer_permissions_batch  # type: ignore[attr-defined]
        return reviewer

    def second_llm(self) -> LLMClient | None:
        """The second reviewer's client, built on first use: by default a model of another family."""
        if self._second is not None or self._second_failed:
            return self._second
        from autocedar.policy_audit import model_family, other_family_provider

        args = self.args
        provider = getattr(args, "audit_provider", None)
        model = getattr(args, "audit_model", None)
        if provider is None and model is None:
            family = model_family(getattr(self.review_llm, "_provider", "") or self.config.provider,
                                  getattr(self.review_llm, "_model", "") or "")
            provider = other_family_provider({family})
        try:
            second = resolve_provider_config(session=SessionOverrides(
                provider=provider or self.config.provider,
                model=model,
                reasoning_effort=getattr(args, "audit_effort", None),
            ))
            _require_provider_auth(second.provider)
            self._second = LLMClient(provider=second.provider, model=second.model,
                                     effort=second.reasoning_effort or DEFAULT_EFFORT)
            print(f"second reviewer: {second.provider}:{second.model or 'default'}", flush=True)
        except (SystemExit, Exception) as exc:
            self._second_failed = True
            print(f"second reviewer unavailable: {exc}", flush=True)
        return self._second

    def settle_map(self, intent_map):
        second = self.second_llm()
        if second is None:
            from autocedar.corpus import AtomDecision

            return AtomDecision(atom_name="intent_map", action="reject",
                                reason="No second reviewer is available.", edit_delta={})
        return ModelReviewer(second, self.spec_text)(intent_map)

    def judge_map_objection(self, question):
        """The second reviewer judges the writer's map objections: the writer's own family tends to agree."""
        second = self.second_llm()
        if second is None:
            from autocedar.corpus import AtomDecision

            return AtomDecision(atom_name="writer_map_objection", action="reject",
                                reason="No second reviewer is available, so the map stands.", edit_delta={})
        return ModelReviewer(second, self.spec_text)(question)

    def pipeline_options(self) -> dict[str, Any]:
        args = self.args
        return {
            "max_schema_gap_repairs": getattr(args, "max_schema_gap_repairs", None),
            "max_map_rounds": getattr(args, "max_map_rounds", MAP_ROUNDS),
            "max_property_proposals": getattr(args, "max_proposals", DEFAULT_MAX_PROPERTY_PROPOSALS),
            "noisy": getattr(args, "noisy", False),
            "settle_map": self.settle_map if _model_review_enabled(args) else None,
            "judge_map_objection": self.judge_map_objection if _model_review_enabled(args) else None,
            "parallel": max(1, getattr(args, "parallel", 1) or 1),
        }

    def feedback(self, result: Any, out: Path) -> Any:
        """Run the feedback rounds after a run; returns the result of the last resume, or ``result``."""
        rounds = getattr(self.args, "audit_rounds", 0) or 0
        if rounds <= 0 or not str(getattr(result, "session_dir", "")):
            return result
        from autocedar.feedback import run_feedback_rounds

        last = {"result": result}
        session_id = Path(result.session_dir).name

        def resume(patched: Path, resumed_out: Path):
            spec = sorted((patched / "input").glob("*"))[0]
            last["result"] = author_pipeline(
                spec_path=spec,
                output_dir=resumed_out,
                session_id=session_id,
                review_atom=self.reviewer(),
                **author_hooks(self.llm, model=self.config.model, provider=self.config.provider),
                resume_from=patched,
                run_incremental_checks=False,
                **self.pipeline_options(),
            )
            return last["result"]

        final, history = run_feedback_rounds(
            Path(result.session_dir),
            rounds=rounds,
            out_dir=out / "feedback",
            resume=resume,
            audit_llm=self.second_llm,
        )
        print(f"feedback: {len(history)} round(s); final session {final}")
        return last["result"]


def _model_review_enabled(args: argparse.Namespace) -> bool:
    # ``auto_approve`` is the attribute name older callers still pass.
    return bool(getattr(args, "model_review", False) or getattr(args, "auto_approve", False))


def _authoring_completed(result: object) -> bool:
    """Return true when the pipeline produced its final candidate artifact.

    Process completion and human semantic approval are intentionally separate:
    a ``--model-review`` run may complete successfully while its
    ``final_user_approved`` field remains false.
    """
    candidate_path = getattr(result, "candidate_path", None)
    if candidate_path is None:
        return False
    try:
        return Path(candidate_path).is_file()
    except TypeError:
        return False


def _can_prompt_for_secret() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _prompt_for_missing_api_key(*, allow_skip: bool) -> bool:
    provider = resolve_provider_config().provider
    if provider not in {"anthropic", "openai"}:
        return True
    credential = resolve_api_key(provider)
    if credential.api_key:
        return True
    if not _can_prompt_for_secret():
        return False

    print(
        f"The {provider} API key is not configured in the environment, project .env, "
        f"or user auth store ({AuthStore().path}).",
    )
    entered = getpass.getpass(
        f"Paste {provider} API key to save, or press Enter to continue without it: ",
    )
    value = normalize_anthropic_api_key(entered) if provider == "anthropic" else entered.strip()
    if not value:
        if allow_skip:
            print("Continuing without an API key. Open-ended chat/model calls will be limited.")
            return False
        raise SystemExit(f"Cancelled. Run `autocedar auth login {provider}` when you have the key.")
    if provider == "anthropic" and not is_real_anthropic_api_key(value):
        raise SystemExit(
            "That does not look like a real Anthropic API key. "
            "Run `autocedar apikey` again and paste the full key.",
        )
    if provider == "anthropic":
        model = ANTHROPIC_API_KEY_VALIDATION_MODEL
        try:
            validate_anthropic_api_key(value, model=model)
        except Exception as exc:
            raise SystemExit(format_api_key_validation_error(exc, model=model)) from exc
    store = AuthStore()
    store.set_api_key(provider, value)
    print(f"Saved {provider} API key to {store.path} ({_mask_secret(value)}).")
    return True


def _require_api_key_for_llm_command() -> None:
    _require_provider_auth(resolve_provider_config().provider)


def _require_provider_auth(provider: str) -> None:
    canonical = canonical_provider_id(provider)
    if canonical not in {"anthropic", "openai"}:
        return
    credential = resolve_api_key(canonical)
    if credential.api_key:
        return
    if canonical == resolve_provider_config().provider and _prompt_for_missing_api_key(allow_skip=False):
        return
    raise SystemExit(
        f"{canonical} API authentication is not configured. "
        f"Run `autocedar auth login {canonical}`, choose codex/claude-cli, "
        "or configure the local provider.",
    )


if __name__ == "__main__":
    raise SystemExit(main())
