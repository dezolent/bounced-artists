"""Read-only gates. No task arguments, environment values or raw receipts."""
import json
import os

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder
from provenance.queue_monitor import drain_errors, jobs_report, locks, read_signals, sample


def diagnose(mode):
    report = jobs_report()
    signals = read_signals()
    errors = []
    if report["truncated"]:
        errors.append("incomplete_inventory")
    if mode != "preflight":
        report.update(sample())
        if not report["broker"] or not report["coverage"]:
            errors.append("broker_or_workers_unknown")
        if not report.get("durable"):
            errors.append("broker_durability_unknown")
    report["locks"] = locks()
    report["paused"] = bool(report.get("dispatch_disabled") or (signals["control"] or {}).get("paused"))
    report["scheduler"] = signals["scheduler"]
    report["dispatcher"] = signals["dispatcher"]
    report["refresh"] = signals["refresh"]
    if mode in ("drain","staged"):
        errors.extend(drain_errors(report))
    if mode != "drain":
        if report["unsafe"]:
            errors.append("unsafe_jobs")
        if report["expired"]:
            errors.append("expired_claims")
        if report["locks"]["cron"]:
            errors.append("cron_active")
    if mode == "preflight":
        from provenance.collectors.cutover import queue_topology
        from provenance.collectors.http import CollectionError
        try:
            queue_topology()
            if os.getenv("ARTIST_SCRAPER_MODE") != "self_hosted" or os.getenv("ARTIST_HOSTED_FALLBACK"):
                errors.append("invalid_queue_topology")
        except CollectionError:
            errors.append("invalid_queue_topology")
        if report["locks"]["beat"] or report["locks"]["queue"] or report["leases"] or report["open_runs"]:
            errors.append("work_in_progress")
    if mode == "running":
        if not report["scheduler"] or report["locks"]["beat"] != 1:
            errors.append("scheduler_unknown")
        if not (report["dispatcher"] or {}).get("success") or report["paused"]:
            errors.append("dispatch_stopped")
        if report["oldest_due_seconds"] > 900:
            errors.append("runnable_backlog")
        if not (report["refresh"] or {}).get("success"):
            errors.append("refresh_unknown")
    return dict(report, mode=mode, errors=errors, ok=not errors)


class Command(BaseCommand):
    help = "Read-only queue diagnostics, preflight or two-sample drain. All output is sanitized JSON."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group()
        for mode in ("preflight","drain","staged"):
            group.add_argument("--"+mode, action="store_const", const=mode, dest="mode")
        parser.add_argument("--json", action="store_true")

    def handle(self, **options):
        mode = options.get("mode") or "running"
        try:
            result = diagnose(mode)
            if mode in ("drain","staged") and result["ok"]:
                result = diagnose(mode)
        except Exception:
            result = {"ok":False,"errors":["diagnostic_unavailable"],"mode":mode}
        self.stdout.write(json.dumps(result,cls=DjangoJSONEncoder,sort_keys=True))
        if not result["ok"]:
            raise CommandError("Queue check failed. Review the diagnostic codes.")
