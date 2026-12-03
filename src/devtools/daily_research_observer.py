"""Read-only research observations and durable run-local steering requests."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from .daily_research_digest import FACETS, TOPICS, http_url, identity, lock, now, process_birth, read_json, read_token, state_file, write_json


def run_state(config: dict, day: str, run_id: str | None) -> tuple[Path, dict]:
    path = state_file(config, day)
    state = read_json(path, {})
    if run_id and state.get("run_id") != run_id:
        raise ValueError("Run identity mismatch or run not started")
    return path, state


def requests(work: Path, state: dict) -> list[dict]:
    return [row for path in sorted((work / "steering").glob("*.json")) if (row := read_json(path)).get("run_id") == state.get("run_id")]


def request_view(request: dict, state: dict) -> dict:
    receipt = state.get("steering", {}).get(request["request_id"], {})
    return {**request, "status": receipt.get("status", "accepted"), "result_status": receipt.get("result_status", "pending"), "instruction_fulfillment": "not_asserted", **receipt}


def submit(config: dict, day: str, run_id: str, payload: Any) -> dict:
    if not isinstance(payload, dict) or set(payload) - {"request_id", "instruction", "candidate_ids"}:
        raise ValueError("Expected request_id, instruction and optional candidate_ids")
    request_id, instruction = payload.get("request_id"), payload.get("instruction")
    candidates = payload.get("candidate_ids", [])
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", request_id):
        raise ValueError("request_id must be a safe 1-80 character identifier")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("instruction must be nonempty text")
    if not isinstance(candidates, list) or any(not isinstance(key, str) for key in candidates):
        raise ValueError("candidate_ids must be a list of existing IDs")
    content = {"request_id": request_id, "instruction": instruction, "candidate_ids": list(dict.fromkeys(candidates))}
    path = state_file(config, day)
    with lock(path.parent / "control.lock"):
        _, state = run_state(config, day, run_id)
        destination = path.parent / "steering" / (request_id + ".json")
        existing = read_json(destination)
        if existing is not None:
            if any(existing.get(key) != value for key, value in content.items()) or existing.get("run_id") != run_id:
                raise ValueError("request_id already has different content")
            return {**request_view(existing, state), "idempotent": True, "request_path": str(destination)}
        if state.get("status") == "completed" or state.get("research_finalized") or state.get("research_status") == "completed" or state.get("steering_closed"):
            raise ValueError("Run research is completed or finalized; use the next run")
        if any(key not in state.get("candidates", {}) for key in candidates):
            raise ValueError("candidate_ids contains an undiscovered candidate")
        request = {**content, "run_id": run_id, "accepted_at": now()}
        write_json(destination, request)
        return {**request_view(request, state), "idempotent": False, "request_path": str(destination)}


def evidence_complete(state: dict, key: str) -> str | None:
    candidate = state["candidates"][key]
    if candidate.get("history_status") == "already_reported":
        return "previously_reported_evidence"
    assessment = candidate.get("assessment") or {}
    if assessment.get("read_level") not in {"key_body", "body_and_figures"}:
        return None
    for read in candidate.get("reads", []):
        if read.get("assessment") and Path(read["path"]).exists() and any(action.get("candidate_id") == key and action.get("status") == "success" for token, action in state.get("actions", {}).items() if token.startswith("read:")):
            return "saved_body_evidence"
    return None


def consume(runner: Any) -> list[dict]:
    """Acknowledge once and journal selected reads in the same state checkpoint."""
    with lock(runner.work / "control.lock"):
        receipts = runner.state.setdefault("steering", {})
        for request in requests(runner.work, runner.state):
            key = request["request_id"]
            if key in receipts:
                continue
            receipt = {**request, "status": "applied", "applied_at": now(), "result_status": "pending", "instruction_fulfillment": "not_asserted", "candidate_results": {}}
            receipts[key] = receipt
            for candidate_id in request["candidate_ids"]:
                candidate = runner.state["candidates"][candidate_id]
                reused = evidence_complete(runner.state, candidate_id)
                if reused:
                    receipt["candidate_results"][candidate_id] = {"status": "reused", "evidence": reused}
                    continue
                action = {"candidate_id": candidate_id, "url": http_url(candidate["url"]), "pages": [], "image_urls": [], "reason": request["instruction"]}
                queue = candidate.setdefault("pending_reads", [])
                if action not in queue:
                    queue.append(action)
                receipt["candidate_results"][candidate_id] = {"status": "pending", "request": action}
        runner.save()
    applied = [{key: receipt[key] for key in ("request_id", "instruction", "candidate_ids")} for receipt in receipts.values() if receipt["status"] == "applied"]
    context = read_json(runner.work / "research-context.json", {})
    context["user_adjustments"] = applied
    write_json(runner.work / "research-context.json", context)
    return applied


def update_results(runner: Any, *, closed: bool = False, reason: str = "") -> None:
    for receipt in runner.state.get("steering", {}).values():
        if receipt["status"] != "applied":
            continue
        outcomes = receipt.get("candidate_results", {})
        for key, outcome in outcomes.items():
            if outcome["status"] == "reused":
                continue
            action = outcome["request"]
            candidate = runner.state["candidates"][key]
            url = action["url"]
            if candidate.get("identity", "").startswith("arxiv:") and re.search(r"v\d+$", candidate.get("version", "")) and identity({"url": url})[1] == candidate["identity"].removeprefix("arxiv:"):
                url = "https://arxiv.org/pdf/" + candidate["version"]
            result = runner.state["actions"].get(read_token(key, url, action["pages"], action.get("image_urls", [])), {})
            if result.get("status") == "success":
                outcome["status"] = "reused" if result.get("already_reported") or result.get("reused_from_action") else "complete"
            elif candidate.get("history_status") == "already_reported":
                outcome["status"] = "reused"
            elif closed:
                outcome.update(status="deferred", reason=reason)
        if outcomes:
            receipt["result_status"] = "complete" if all(value["status"] in {"complete", "reused"} for value in outcomes.values()) else "deferred" if closed else "pending"
        elif closed:
            # An instruction reaching a planner is not proof its research goal succeeded.
            receipt["result_status"] = "not_asserted"


def close(runner: Any, reason: str, *, unless_pending: bool = False) -> bool:
    """Serialize final planning boundary with submit; acknowledge every accepted file."""
    with lock(runner.work / "control.lock"):
        receipts = runner.state.setdefault("steering", {})
        pending = [request for request in requests(runner.work, runner.state) if request["request_id"] not in receipts]
        if pending and unless_pending:
            return False
        for request in pending:
            receipts[request["request_id"]] = {**request, "status": "deferred", "result_status": "deferred", "instruction_fulfillment": "not_asserted", "reason": reason, "deferred_at": now()}
        update_results(runner, closed=True, reason=reason)
        runner.state["steering_closed"] = True
        runner.save()
    return True


def mark(runner: Any, phase: str) -> None:
    runner.state["phase"] = {"name": phase, "started_at": now()}
    runner.save()


def excerpt(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit] + "…"


def monitor(config: dict, day: str, run_id: str, *, details: bool = False) -> dict:
    path, state = run_state(config, day, run_id)
    birth = state.get("process_birth")
    active = bool(birth and state.get("pid") and process_birth(state["pid"]) == birth)
    status = "interrupted" if state.get("status") in {"running", "starting"} and not active else state.get("status")
    candidates = state.get("candidates", {})
    jobs = state.get("article_jobs", {})
    selected, live_jobs, unmerged_jobs = [], 0, 0
    for job in jobs.values():
        if job.get("status") == "merged":
            continue
        unmerged_jobs += 1
        live = bool(job.get("process_birth") and job.get("pid") and process_birth(job["pid"]) == job["process_birth"])
        live_jobs += live
        if not live:
            continue
        worker = read_json(Path(job["work"]) / "state.json", {})
        for key in job.get("candidate_ids", []):
            candidate = worker.get("candidates", {}).get(key, candidates.get(key, {}))
            pending: dict = candidate.get("pending_read") or next(iter(candidate.get("pending_reads", [])), {})
            selected.append({"candidate_id": key, "title": candidate.get("title", key), "url": candidate.get("url"), "reason": pending.get("reason", "尚无持久选择理由"), "job_id": job["id"]})
    findings = [{"candidate_id": key, "title": candidate.get("title", key), "url": candidate.get("url"), "read_level": assessment.get("read_level"), "explanation": assessment.get("explanation", ""), "relevance": assessment.get("relevance", ""), "conditions": assessment.get("conditions", ""), "evidence": assessment.get("evidence", []), "history_status": candidate.get("history_status"), "focus": assessment.get("focus", False), "curated": assessment.get("curated", False)} for key, candidate in candidates.items() if (assessment := candidate.get("assessment")) and assessment.get("read_level") in {"key_body", "body_and_figures"}]
    findings.sort(key=lambda row: (row["focus"], row["curated"]), reverse=True)
    coverage = {}
    for topic in [row["id"] for row in config.get("topics", [])] or TOPICS:
        keys = [key for key, candidate in candidates.items() if topic in candidate.get("topics", [])]
        coverage[topic] = {"candidate_records": len(keys), "unique_identities": len({identity(candidates[key])[0] for key in keys}), "body_assessments": sum(bool(candidates[key].get("assessment", {}).get("read_level") in {"key_body", "body_and_figures"}) for key in keys), "query_facets": {source: [facet for facet in FACETS if state.get("coverage", {}).get(source + ":" + topic + ":" + facet)] for source in config["sources"]}, "weekly_touched": bool(state.get("coverage", {}).get("weekly:" + topic))}
    request_rows = [request_view(request, state) for request in requests(path.parent, state)]
    request_rows.sort(key=lambda row: (row["status"] == "accepted", row["accepted_at"]), reverse=True)
    read_actions = [action for token, action in state.get("actions", {}).items() if token.startswith("read:")]
    phase = state.get("phase")
    if not phase:
        phase = {"name": "finished" if state.get("status") == "completed" else "research_finalized" if state.get("research_finalized") else "available_saved_state", "basis": "saved_result_status; historical stages unavailable"}
    next_action = "Linux 继续当前阶段，在下一规划边界采纳调整。" if active else "运行已收口；后续偏好用于下一运行。" if state.get("steering_closed") or state.get("research_finalized") or state.get("status") == "completed" else "核对阻碍后按同一 run_id 恢复；恢复使用新的配置执行尝试。"
    blockers = ["历史执行故障记录（当前影响需核对）：" + error for error in state.get("errors", [])]
    if state.get("notification_action_required"):
        blockers.append(state["notification_action_required"])
    if not active and unmerged_jobs:
        blockers.append(f"{unmerged_jobs} 个阅读任务尚未合并；活跃进程 {live_jobs}，恢复时核对并保留已有结果。")
    limit = None if details else 5
    if not details:
        # Counts remain exact; full text and receipts are available through --details.
        selected = [{**row, "title": excerpt(row["title"], 100), "reason": excerpt(row["reason"], 160)} for row in selected]
        findings = [{**row, "title": excerpt(row["title"], 100), "explanation": excerpt(row["explanation"], 160), "relevance": excerpt(row["relevance"], 100), "conditions": excerpt(row["conditions"], 100), "evidence": [{key: excerpt(str(value), 160) for key, value in entry.items()} for entry in row["evidence"][:3]]} for row in findings]
        blockers = [excerpt(value, 240) for value in blockers]
        request_rows = [{**row, "instruction": excerpt(row["instruction"], 160), "candidate_count": len(row["candidate_ids"]), "candidate_ids": row["candidate_ids"][:5], "candidate_results": {key: {field: value for field, value in outcome.items() if field != "request"} for key, outcome in list(row.get("candidate_results", {}).items())[:5]}} for row in request_rows]
    return {"run_id": run_id, "date": day, "status": status, "active": active, "phase": phase, "research_status": state.get("research_status"), "report_status": state.get("report_status"), "notification_status": state.get("notification_status"), "updated_at": state.get("updated_at"), "research_deadline": state.get("research_deadline"), "coverage": coverage, "v2_progress": state.get("v2_progress"), "model_calls": state.get("model_calls", []), "service_calls": state.get("service_calls", []), "counts": {"candidate_records": len(candidates), "unique_identities": len({identity(candidate)[0] for candidate in candidates.values()}), "article_jobs_total": len(jobs), "article_jobs_unmerged": unmerged_jobs, "article_processes_active": live_jobs, "read_requests_recorded": len(read_actions), "read_requests_succeeded": sum(action.get("status") == "success" for action in read_actions), "saved_body_assessments": len(findings), "selected_active_total": len(selected), "requests_total": len(request_rows), "blockers_total": len(blockers)}, "selected_active": selected[:limit], "findings": findings[:limit], "blockers": blockers[:limit], "next_action": next_action, "requests": request_rows[:limit], "stop_reason": state.get("stop_reason"), "execution_attempt": state.get("execution_attempts", [None])[-1], "display_limit": limit, "text_excerpted": not details, "paths": {"state": str(path), "report": state.get("report_path"), "requests": str(path.parent / "steering"), "context": str(path.parent / "research-context.json"), "logs": str(Path(config["log_dir"]) / run_id), "details_command": f"monitor --run-id {run_id} --details"}}


def markdown(value: dict) -> str:
    phase = {"plan": "规划", "search": "检索", "reading": "并行阅读", "synthesis": "综合", "report": "生成报告", "ingest": "入库", "notify": "通知", "finished": "本次执行结束", "research_finalized": "研究已收口，历史发布阶段未记录", "available_saved_state": "仅有已保存状态，历史阶段未记录"}.get(value["phase"]["name"], value["phase"]["name"])
    status = {"completed": "完成", "partial": "部分完成", "interrupted": "中断", "running": "运行中", "starting": "启动中"}.get(value["status"], value["status"])
    lines = [f"运行 {value['run_id']}：{status}；阶段 {phase}；协调进程 {'运行中' if value['active'] else '未运行'}。", ""]
    count = value["counts"]
    lines.append(f"候选记录 {count['candidate_records']}，独立身份 {count['unique_identities']}；活跃阅读进程 {count['article_processes_active']}；已保存正文评估 {count['saved_body_assessments']}。")
    for topic, coverage in value["coverage"].items():
        touched = sum(len(facets) for facets in coverage["query_facets"].values())
        lines.append(f"- {topic}：候选 {coverage['candidate_records']}，正文评估 {coverage['body_assessments']}；已触及查询维度 {touched}（触及不等于研究完成）。")
    for name, heading in (("selected_active", "正在阅读"), ("findings", "已保存正文发现"), ("blockers", "已记录故障与待核实事项"), ("requests", "调整请求")):
        lines.extend(["", heading + "："])
        for row in value[name]:
            if isinstance(row, str):
                lines.append("- " + row)
            elif name == "requests":
                lines.append(f"- {row['request_id']}：{row['status']}；结果 {row['result_status']}；{row['instruction']}")
            else:
                lines.append(f"- {row['title']}：{row.get('reason') or row.get('explanation', '')}；{row.get('url', '')}")
                if row.get("relevance"):
                    lines.append("  联系：" + row["relevance"])
        if not value[name]:
            lines.append("暂无对应持久记录。")
    lines.extend(["", "下一步：" + value["next_action"], "默认显示最多5项及文字节选；完整明细：" + value["paths"]["details_command"] if value["text_excerpted"] else "完整明细已展示；状态中保留全部记录。", "状态：" + value["paths"]["state"], "报告：" + str(value["paths"]["report"])])
    return "\n".join(lines)
