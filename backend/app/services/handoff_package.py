"""隔离交接文件导出领域服务。

班务人员凭留存策略为指定范围（如 Q41）办理隔离交接文件：
打包请求受理时固化一份证据快照（旧证据），领取前可按新登记依据复核升版，
接班人领取并核对后签发唯一一份接手资格，正式接班后仍可凭原回执办理补审轮次。

关键可靠性约束：
- 受理时落盘快照，之后补登记的隔离依据（如 R12）不会改变已承诺交付的旧包；
- 异常只收已确认且其来源报告属于本范围的记录，范围外异常不得带入文件；
- 每个交接包最多一份接手资格，重发核对请求只回原资格并说明证据代次。
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
import time
from typing import Any

from app.services import service_for
from app.store import store


class HandoffError(Exception):
    """交接包业务错误，由路由层翻译成 HTTP 状态码。"""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


EVIDENCE_OLD = "旧证据"
EVIDENCE_EXTENDED = "追加后一轮正式证据"

STATUS_ACCEPTED = "已受理"
STATUS_PICKED = "已领取"
STATUS_TAKEN = "已接班"


class HandoffPackageService:
    def __init__(self) -> None:
        # 与模块记录共用同一个 sqlite 文件，交接包数据独立建表，事务互不嵌套。
        self.path = store.path

    @contextmanager
    def _db(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS handoff_packages (
                    id INTEGER PRIMARY KEY,
                    package_ref TEXT UNIQUE NOT NULL,
                    request_ref TEXT UNIQUE NOT NULL,
                    scope TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    request_worker TEXT NOT NULL,
                    receipt_ref TEXT NOT NULL,
                    accepted_manifest TEXT NOT NULL,
                    current_manifest TEXT NOT NULL,
                    accepted_at REAL NOT NULL,
                    pickup_worker TEXT,
                    claimed_at REAL,
                    delivered_version INTEGER,
                    created_at REAL NOT NULL
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS handoff_claims (
                    id INTEGER PRIMARY KEY,
                    claim_ref TEXT UNIQUE NOT NULL,
                    package_id INTEGER NOT NULL UNIQUE,
                    scope TEXT NOT NULL,
                    worker TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    evidence_generation TEXT NOT NULL,
                    source_receipt_ref TEXT NOT NULL,
                    verified_manifest TEXT NOT NULL,
                    source_reports TEXT NOT NULL,
                    created_at REAL NOT NULL
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS handoff_supplements (
                    id INTEGER PRIMARY KEY,
                    supplement_ref TEXT UNIQUE NOT NULL,
                    claim_id INTEGER NOT NULL,
                    package_id INTEGER NOT NULL,
                    round_no INTEGER NOT NULL,
                    scope TEXT NOT NULL,
                    source_receipt_ref TEXT NOT NULL,
                    manifest TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(claim_id, round_no)
                )"""
            )
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ 范围归集

    @staticmethod
    def _covers(row: dict[str, Any], scope: str, fields: tuple[str, ...]) -> bool:
        """范围命中：仅以主业务标识字段中的范围编号判定，附注等自由文本不构成归属。"""
        return any(
            isinstance(row.get(field), str) and scope in row[field]
            for field in fields
        )

    def build_manifest(self, scope: str) -> dict[str, Any]:
        """按当前登记数据构建范围清单。异常只收来源报告属于本范围的有效记录。"""
        retention_rows = [
            row for row in store.rows("retention")
            if row.get("status") == "已确认"
            and self._covers(row, scope, ("清理范围", "登记编号"))
        ]
        quarantine_rows = [
            row for row in store.rows("quarantine")
            if row.get("status") == "已确认"
            and self._covers(row, scope, ("任务编号", "登记编号"))
        ]
        task_refs = {str(row.get("任务编号")) for row in quarantine_rows}
        report_rows = [
            row for row in store.rows("report")
            if str(row.get("任务编号")) in task_refs
        ]
        report_ids = {str(row.get("id")) for row in report_rows}
        # 有效异常：已确认且挂在本范围来源报告下；范围外报告的异常在此被截断。
        anomaly_rows = [
            row for row in store.rows("anomaly")
            if row.get("status") == "已确认"
            and str(row.get("报告编号")) in report_ids
        ]

        eligibility = []
        for basis in quarantine_rows:
            linked = [
                report for report in report_rows
                if str(report.get("任务编号")) == str(basis.get("任务编号"))
            ]
            confirmed = [report for report in linked if report.get("status") == "已确认"]
            eligibility.append({
                "quarantine_id": basis.get("id"),
                "quarantine_ref": basis.get("登记编号"),
                "task_ref": basis.get("任务编号"),
                "report_refs": [report.get("登记编号") for report in confirmed],
                "eligible": bool(confirmed),
                "reason": "来源报告已签收，具备接手资格" if confirmed
                else "缺少已签收的来源报告，暂不具备接手资格",
            })

        return {
            "scope": scope,
            "generated_at": time.time(),
            "retention_policies": retention_rows,
            "quarantine_bases": quarantine_rows,
            "source_reports": report_rows,
            "valid_anomalies": anomaly_rows,
            "eligibility": eligibility,
            "basis_ids": [basis.get("id") for basis in quarantine_rows],
            "report_ids": [report.get("id") for report in report_rows],
            "anomaly_ids": [anomaly.get("id") for anomaly in anomaly_rows],
        }

    @staticmethod
    def _summary(manifest: dict[str, Any]) -> dict[str, Any]:
        return {
            "scope": manifest["scope"],
            "version_basis_ids": manifest["basis_ids"],
            "counts": {
                "retention_policies": len(manifest["retention_policies"]),
                "quarantine_bases": len(manifest["quarantine_bases"]),
                "source_reports": len(manifest["source_reports"]),
                "valid_anomalies": len(manifest["valid_anomalies"]),
                "eligible_bases": sum(1 for item in manifest["eligibility"] if item["eligible"]),
            },
        }

    def _row_to_package(self, row: sqlite3.Row) -> dict[str, Any]:
        accepted = json.loads(row["accepted_manifest"])
        current = json.loads(row["current_manifest"])
        return {
            "id": row["id"],
            "package_ref": row["package_ref"],
            "request_ref": row["request_ref"],
            "scope": row["scope"],
            "status": row["status"],
            "version": row["version"],
            "request_worker": row["request_worker"],
            "receipt_ref": row["receipt_ref"],
            "accepted_at": row["accepted_at"],
            "pickup_worker": row["pickup_worker"],
            "claimed_at": row["claimed_at"],
            "delivered_version": row["delivered_version"],
            "accepted_manifest": self._summary(accepted),
            "current_manifest": self._summary(current),
        }

    # ------------------------------------------------------------------ 打包请求

    def request_package(self, scope: str, worker: str, request_ref: str) -> dict[str, Any]:
        """受理打包请求并固化第一版证据；相同 request_ref 重发只回原受理答复。"""
        scope = scope.strip()
        worker = worker.strip()
        request_ref = request_ref.strip()
        if not scope or not worker or not request_ref:
            raise HandoffError(400, "scope、worker、request_ref 均不能为空")

        with self._db() as conn:
            existing = conn.execute(
                "SELECT * FROM handoff_packages WHERE request_ref=?", (request_ref,)
            ).fetchone()
            if existing is not None:
                package = self._row_to_package(existing)
                return {
                    "ok": True,
                    "idem": True,
                    "message": (
                        f"打包请求 {request_ref} 已受理过，沿用原受理回执 "
                        f"{existing['receipt_ref']}，不重复建包"
                    ),
                    "package": package,
                }

            manifest = self.build_manifest(scope)
            if not manifest["retention_policies"]:
                raise HandoffError(
                    400,
                    f"留存策略未覆盖范围 {scope}（无已确认策略），无法办理隔离交接导出",
                )

            now = time.time()
            next_id = conn.execute(
                "SELECT COALESCE(MAX(id),0)+1 AS next_id FROM handoff_packages"
            ).fetchone()["next_id"]
            package_ref = f"HP-{scope}-{next_id:04d}"
            receipt_ref = f"HPR-{next_id:04d}"
            encoded = json.dumps(manifest, ensure_ascii=False)
            conn.execute(
                """INSERT INTO handoff_packages(
                    id, package_ref, request_ref, scope, version, status, request_worker,
                    receipt_ref, accepted_manifest, current_manifest, accepted_at, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    next_id, package_ref, request_ref, scope, 1, STATUS_ACCEPTED, worker,
                    receipt_ref, encoded, encoded, now, now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM handoff_packages WHERE id=?", (next_id,)
            ).fetchone()
            return {
                "ok": True,
                "idem": False,
                "message": (
                    f"打包请求已受理，交接查验回执 {receipt_ref} 已签发；"
                    f"当前为第 1 版证据（{EVIDENCE_OLD}），"
                    f"范围 {scope} 含隔离依据 {len(manifest['quarantine_bases'])} 份"
                ),
                "package": self._row_to_package(row),
            }

    # ---------------------------------------------------------- 领取前复核新依据

    def refresh_package(self, package_id: int) -> dict[str, Any]:
        """领取前按最新登记复核：发现新依据则升版，已受理的旧包快照保持不变。"""
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM handoff_packages WHERE id=?", (package_id,)
            ).fetchone()
            if row is None:
                raise HandoffError(404, f"交接包 {package_id} 不存在")
            if row["status"] != STATUS_ACCEPTED:
                raise HandoffError(
                    409,
                    f"交接包 {row['package_ref']} 已{row['status']}，"
                    "领取后不得再复核改版，新依据请走接班后的补审",
                )

            old_manifest = json.loads(row["current_manifest"])
            new_manifest = self.build_manifest(row["scope"])
            old_basis = set(old_manifest["basis_ids"])
            new_basis = set(new_manifest["basis_ids"])
            added = [
                basis.get("登记编号") or basis.get("id")
                for basis in new_manifest["quarantine_bases"]
                if basis.get("id") not in old_basis
            ]
            if not new_basis.difference(old_basis):
                return {
                    "ok": True,
                    "message": f"未发现新登记的隔离依据，版本保持第 {row['version']} 版",
                    "package": self._row_to_package(row),
                    "added_bases": [],
                }

            next_version = row["version"] + 1
            new_manifest["scope"] = row["scope"]
            conn.execute(
                "UPDATE handoff_packages SET version=?, current_manifest=? WHERE id=?",
                (next_version, json.dumps(new_manifest, ensure_ascii=False), package_id),
            )
            row = conn.execute(
                "SELECT * FROM handoff_packages WHERE id=?", (package_id,)
            ).fetchone()
            return {
                "ok": True,
                "message": (
                    f"已按最新登记复核：新增隔离依据 {'、'.join(map(str, added))}，"
                    f"当前版本升至第 {next_version} 版；"
                    f"受理回执 {row['receipt_ref']} 承诺的第 1 版旧包保持不变"
                ),
                "package": self._row_to_package(row),
                "added_bases": added,
            }

    # ---------------------------------------------------------------- 领取文件

    def pickup(self, package_id: int, worker: str, evidence: str = "accepted") -> dict[str, Any]:
        """接班人实际领取交接文件；evidence 决定交付旧证据还是追加后的正式证据。"""
        if evidence not in ("accepted", "current"):
            raise HandoffError(400, "evidence 仅支持 accepted（旧证据）或 current（最新版）")
        worker = worker.strip()
        if not worker:
            raise HandoffError(400, "worker 不能为空")
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM handoff_packages WHERE id=?", (package_id,)
            ).fetchone()
            if row is None:
                raise HandoffError(404, f"交接包 {package_id} 不存在")
            if row["status"] == STATUS_TAKEN:
                raise HandoffError(409, f"交接包 {row['package_ref']} 已完成接班，不能再次领取")
            if row["status"] == STATUS_PICKED:
                if row["pickup_worker"] != worker:
                    raise HandoffError(409, f"交接包 {row['package_ref']} 已被 {row['pickup_worker']} 领取")
                generation = self._generation(row, row["delivered_version"])
                return {
                    "ok": True,
                    "idem": True,
                    "message": (
                        f"交接文件已领取过，交付证据仍为{generation}（第 {row['delivered_version']} 版），"
                        "不重复发放"
                    ),
                    "package": self._row_to_package(row),
                }

            delivered_version = 1 if evidence == "accepted" else row["version"]
            conn.execute(
                """UPDATE handoff_packages
                   SET status=?, pickup_worker=?, claimed_at=?, delivered_version=?
                   WHERE id=?""",
                (STATUS_PICKED, worker, time.time(), delivered_version, package_id),
            )
            row = conn.execute(
                "SELECT * FROM handoff_packages WHERE id=?", (package_id,)
            ).fetchone()
            generation = self._generation(row, delivered_version)
            return {
                "ok": True,
                "idem": False,
                "message": (
                    f"接班人 {worker} 已领取交接文件 {row['package_ref']}，"
                    f"交付证据：{generation}（第 {delivered_version} 版）"
                ),
                "package": self._row_to_package(row),
            }

    @staticmethod
    def _generation(row: sqlite3.Row, version: int) -> str:
        return EVIDENCE_OLD if version <= 1 else EVIDENCE_EXTENDED

    def _manifest_for_version(self, row: sqlite3.Row, version: int) -> dict[str, Any]:
        if version == 1:
            return json.loads(row["accepted_manifest"])
        return json.loads(row["current_manifest"])

    # ------------------------------------------------------------ 接班人核对受理

    def submit_acceptance(self, package_id: int, worker: str) -> dict[str, Any]:
        """接班人提交核对并签发唯一一份接手资格；重发只回原资格。"""
        worker = worker.strip()
        if not worker:
            raise HandoffError(400, "worker 不能为空")
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM handoff_packages WHERE id=?", (package_id,)
            ).fetchone()
            if row is None:
                raise HandoffError(404, f"交接包 {package_id} 不存在")

            existing = conn.execute(
                "SELECT * FROM handoff_claims WHERE package_id=?", (package_id,)
            ).fetchone()
            if existing is not None:
                return {
                    "ok": True,
                    "idem": True,
                    "message": (
                        f"交接包 {row['package_ref']} 已完成接班核对，接手资格 "
                        f"{existing['claim_ref']} 继续有效，不增发第二份；"
                        f"当时接手的是{existing['evidence_generation']}（第 {existing['version']} 版）"
                    ),
                    "claim": self._claim_view(existing),
                }

            if row["status"] == STATUS_ACCEPTED:
                raise HandoffError(409, "交接文件尚未领取，不能提交接班核对")
            if row["status"] != STATUS_PICKED:
                raise HandoffError(409, f"交接包当前状态 {row['status']} 不可受理")

            delivered_version = row["delivered_version"]
            verified = self._manifest_for_version(row, delivered_version)
            generation = self._generation(row, delivered_version)
            source_reports = [
                {"report_id": report.get("id"), "report_ref": report.get("登记编号")}
                for report in verified["source_reports"]
            ]
            now = time.time()
            claim_id = conn.execute(
                "SELECT COALESCE(MAX(id),0)+1 AS next_id FROM handoff_claims"
            ).fetchone()["next_id"]
            claim_ref = f"HPC-{claim_id:04d}"
            conn.execute(
                """INSERT INTO handoff_claims(
                    id, claim_ref, package_id, scope, worker, version,
                    evidence_generation, source_receipt_ref, verified_manifest,
                    source_reports, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    claim_id, claim_ref, package_id, row["scope"], worker,
                    delivered_version, generation, row["receipt_ref"],
                    json.dumps(verified, ensure_ascii=False),
                    json.dumps(source_reports, ensure_ascii=False), now,
                ),
            )
            conn.execute(
                "UPDATE handoff_packages SET status=? WHERE id=?",
                (STATUS_TAKEN, package_id),
            )
            row = conn.execute(
                "SELECT * FROM handoff_packages WHERE id=?", (package_id,)
            ).fetchone()
            claim = conn.execute(
                "SELECT * FROM handoff_claims WHERE id=?", (claim_id,)
            ).fetchone()
            return {
                "ok": True,
                "idem": False,
                "message": (
                    f"接班核对已受理，接手资格 {claim_ref} 已签发；"
                    f"接手的是{generation}（第 {delivered_version} 版），"
                    f"关联原交接查验回执 {row['receipt_ref']} 与 "
                    f"{len(source_reports)} 份来源报告"
                ),
                "claim": self._claim_view(claim),
                "package": self._row_to_package(row),
            }

    @staticmethod
    def _claim_view(row: sqlite3.Row) -> dict[str, Any]:
        verified = json.loads(row["verified_manifest"])
        return {
            "id": row["id"],
            "claim_ref": row["claim_ref"],
            "package_id": row["package_id"],
            "scope": row["scope"],
            "worker": row["worker"],
            "version": row["version"],
            "evidence_generation": row["evidence_generation"],
            "source_receipt_ref": row["source_receipt_ref"],
            "source_reports": json.loads(row["source_reports"]),
            "verified_basis_ids": verified["basis_ids"],
            "verified_anomaly_ids": verified["anomaly_ids"],
            "created_at": row["created_at"],
        }

    # ---------------------------------------------------------------- 文件导出

    def download_document(self, package_id: int) -> dict[str, Any]:
        """导出同一份交接文件：内容严格等于领取时交付的证据版本。"""
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM handoff_packages WHERE id=?", (package_id,)
            ).fetchone()
            if row is None:
                raise HandoffError(404, f"交接包 {package_id} 不存在")
            if row["status"] == STATUS_ACCEPTED:
                raise HandoffError(409, "交接文件尚未领取，领取后才可导出")
            version = row["delivered_version"]
            manifest = self._manifest_for_version(row, version)
            claim_row = conn.execute(
                "SELECT * FROM handoff_claims WHERE package_id=?", (package_id,)
            ).fetchone()
            document = {
                "document_type": "隔离交接文件",
                "package_ref": row["package_ref"],
                "scope": row["scope"],
                "version": version,
                "evidence_generation": self._generation(row, version),
                "status": row["status"],
                "receipt": {
                    "receipt_ref": row["receipt_ref"],
                    "request_ref": row["request_ref"],
                    "request_worker": row["request_worker"],
                    "accepted_at": row["accepted_at"],
                },
                "retention_policies": manifest["retention_policies"],
                "quarantine_bases": manifest["quarantine_bases"],
                "source_reports": manifest["source_reports"],
                "valid_anomalies": manifest["valid_anomalies"],
                "eligibility": manifest["eligibility"],
            }
            if claim_row is not None:
                document["claim"] = self._claim_view(claim_row)
            return document

    def get_package(self, package_id: int) -> dict[str, Any]:
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM handoff_packages WHERE id=?", (package_id,)
            ).fetchone()
            if row is None:
                raise HandoffError(404, f"交接包 {package_id} 不存在")
            return self._row_to_package(row)

    # -------------------------------------------------------------- 接班后补审

    def supplement_review(
        self,
        claim_id: int,
        bases: list[str] | None = None,
        supplement_ref: str | None = None,
    ) -> dict[str, Any]:
        """正式接班后凭原回执办理一轮指定补审（例如补入 R12 的正式证据）。"""
        if supplement_ref:
            supplement_ref = supplement_ref.strip()
            with self._db() as conn:
                prior = conn.execute(
                    "SELECT * FROM handoff_supplements WHERE supplement_ref=?",
                    (supplement_ref,),
                ).fetchone()
                if prior is not None:
                    return {
                        "ok": True,
                        "idem": True,
                        "message": (
                            f"补审请求 {supplement_ref} 已办理过，沿用第 "
                            f"{prior['round_no']} 轮补审，不重复开立"
                        ),
                        "supplement": self._supplement_view(prior),
                    }

        with self._db() as conn:
            claim = conn.execute(
                "SELECT * FROM handoff_claims WHERE id=?", (claim_id,)
            ).fetchone()
            if claim is None:
                raise HandoffError(404, f"接手资格 {claim_id} 不存在，无法办理补审")

            manifest = self.build_manifest(claim["scope"])
            if bases:
                wanted = {item.strip() for item in bases if item.strip()}

                def _basis_matches(basis: dict[str, Any]) -> bool:
                    task_ref = str(basis.get("任务编号", ""))
                    registered = str(basis.get("登记编号", ""))
                    candidates = {
                        task_ref,
                        registered,
                        # 支持按去范围前缀的短号指定，如 R12 → Q41-R12
                        task_ref.split("-", 1)[1] if "-" in task_ref else task_ref,
                        registered.split("-", 1)[-1],
                    }
                    return bool(wanted.intersection(candidates))

                manifest["quarantine_bases"] = [
                    basis for basis in manifest["quarantine_bases"]
                    if _basis_matches(basis)
                ]
                kept_ids = {basis.get("id") for basis in manifest["quarantine_bases"]}
                manifest["source_reports"] = [
                    report for report in manifest["source_reports"]
                    if any(
                        str(report.get("任务编号")) == str(basis.get("任务编号"))
                        for basis in manifest["quarantine_bases"]
                    )
                ]
                report_ids = {str(report.get("id")) for report in manifest["source_reports"]}
                manifest["valid_anomalies"] = [
                    anomaly for anomaly in manifest["valid_anomalies"]
                    if str(anomaly.get("报告编号")) in report_ids
                ]
                manifest["eligibility"] = [
                    item for item in manifest["eligibility"]
                    if item["quarantine_id"] in kept_ids
                ]
                manifest["basis_ids"] = [basis.get("id") for basis in manifest["quarantine_bases"]]
                manifest["report_ids"] = [report.get("id") for report in manifest["source_reports"]]
                manifest["anomaly_ids"] = [
                    anomaly.get("id") for anomaly in manifest["valid_anomalies"]
                ]
                if not manifest["quarantine_bases"]:
                    raise HandoffError(
                        400,
                        f"指定依据 {'、'.join(sorted(wanted))} 不在范围 {claim['scope']} 的隔离登记中",
                    )

            round_no = conn.execute(
                "SELECT COALESCE(MAX(round_no),0)+1 AS next_round FROM handoff_supplements WHERE claim_id=?",
                (claim_id,),
            ).fetchone()["next_round"]
            supplement_id = conn.execute(
                "SELECT COALESCE(MAX(id),0)+1 AS next_id FROM handoff_supplements"
            ).fetchone()["next_id"]
            ref = supplement_ref or f"HPS-{claim_id:04d}-{round_no}"
            now = time.time()
            conn.execute(
                """INSERT INTO handoff_supplements(
                    id, supplement_ref, claim_id, package_id, round_no, scope,
                    source_receipt_ref, manifest, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    supplement_id, ref, claim_id, claim["package_id"], round_no,
                    claim["scope"], claim["source_receipt_ref"],
                    json.dumps(manifest, ensure_ascii=False), now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM handoff_supplements WHERE id=?", (supplement_id,)
            ).fetchone()
            return {
                "ok": True,
                "idem": False,
                "message": (
                    f"已凭原交接查验回执 {claim['source_receipt_ref']} 办理第 {round_no} 轮补审，"
                    f"补入隔离依据 {len(manifest['quarantine_bases'])} 份、"
                    f"有效异常 {len(manifest['valid_anomalies'])} 条"
                ),
                "supplement": self._supplement_view(row),
            }

    @staticmethod
    def _supplement_view(row: sqlite3.Row) -> dict[str, Any]:
        manifest = json.loads(row["manifest"])
        return {
            "id": row["id"],
            "supplement_ref": row["supplement_ref"],
            "claim_id": row["claim_id"],
            "package_id": row["package_id"],
            "round_no": row["round_no"],
            "scope": row["scope"],
            "source_receipt_ref": row["source_receipt_ref"],
            "basis_ids": manifest["basis_ids"],
            "anomaly_ids": manifest["anomaly_ids"],
            "eligibility": manifest["eligibility"],
            "created_at": row["created_at"],
        }


handoff_package_service = HandoffPackageService()
