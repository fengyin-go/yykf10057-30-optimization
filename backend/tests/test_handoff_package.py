"""隔离交接文件导出的端到端业务契约测试。

覆盖叙事：Q41 两份隔离依据（R11 先登记、R12 后登记），
验证旧证据快照隔离、领取前复核升版、唯一接手资格、范围外异常截断与接班后补审。
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

# 必须在导入 app.store 之前固定独立数据库，避免触碰 runtime/ 下的开发数据。
_TMP = tempfile.mkdtemp(prefix="handoff-test-")
os.environ["WORKBENCH_DB"] = str(Path(_TMP) / "workbench.sqlite3")

from fastapi import HTTPException  # noqa: E402

from app.routers import handoff as handover_router  # noqa: E402
from app.routers.handoff import (  # noqa: E402
    AcceptanceRequest,
    PackageRequest,
    PickupRequest,
    SupplementRequest,
)
from app.services import service_for  # noqa: E402
from app.services.handoff_package import (  # noqa: E402
    EVIDENCE_EXTENDED,
    EVIDENCE_OLD,
    handoff_package_service as svc,
)
from app.store import store  # noqa: E402


def _create(module: str, values: dict, action: str | None = None) -> dict:
    entry, missing = service_for(module).create_entry(values)
    assert not missing, f"缺少字段: {missing}"
    if action:
        service_for(module).run_action(entry["id"], action)
        entry = service_for(module).get_entry(entry["id"])
    return entry


class HandoffPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.created: dict[str, list[int]] = {
            "retention": [], "quarantine": [], "report": [], "anomaly": [],
        }
        with svc._db() as conn:
            conn.execute("DELETE FROM handoff_supplements")
            conn.execute("DELETE FROM handoff_claims")
            conn.execute("DELETE FROM handoff_packages")

    def tearDown(self) -> None:
        for module, ids in self.created.items():
            if not ids:
                continue
            with store.edit(module):
                rows = store.rows(module)
                rows[:] = [row for row in rows if row.get("id") not in ids]

    # ------------------------------------------------------------- 造数辅助

    def add_retention(self) -> dict:
        entry = _create("retention", {
            "保留天数": "90",
            "清理范围": "Q41 隔离交接范围留存",
            "归档目标": "Q41 归档区",
            "执行方式": "到期归档",
            "登记编号": "RETE-Q41",
            "负责人": "留存管理员",
            "生效版本": "1.0",
            "附注": "Q41",
        }, action="发布策略")
        self.created["retention"].append(entry["id"])
        return entry

    def add_quarantine(self, task_ref: str) -> dict:
        entry = _create("quarantine", {
            "任务编号": f"Q41-{task_ref}",
            "隔离原因": f"{task_ref} 校验失败超限",
            "隔离时间": "2026-12-12 08:00",
            "释放条件": "人工复核",
            "登记编号": f"QUAR-Q41-{task_ref}",
            "负责人": "班务甲",
            "生效版本": "1.0",
            "附注": "Q41",
        }, action="确认隔离")
        self.created["quarantine"].append(entry["id"])
        return entry

    def add_report(self, task_ref: str, report_ref: str, *, confirm: bool = True) -> dict:
        entry = _create("report", {
            "任务编号": f"Q41-{task_ref}",
            "校验行数": "10",
            "通过行数": "8",
            "异常行数": "2",
            "登记编号": report_ref,
            "负责人": "校验班",
            "生效版本": "1.0",
            "附注": f"来源报告 {report_ref}",
        }, action="签收报告" if confirm else None)
        self.created["report"].append(entry["id"])
        return entry

    def add_anomaly(self, report_id: int, ref: str, reason: str) -> dict:
        entry = _create("anomaly", {
            "报告编号": str(report_id),
            "行号": "3",
            "字段名": "amount",
            "异常原因": reason,
            "登记编号": ref,
            "负责人": "校验班",
            "生效版本": "1.0",
            "附注": "Q41",
        }, action="确认异常")
        self.created["anomaly"].append(entry["id"])
        return entry

    # ------------------------------------------------- 叙事一：旧包正式交接 + 补审

    def test_old_evidence_handover_then_supplement(self):
        self.add_retention()
        q11 = self.add_quarantine("R11")
        r11 = self.add_report("R11", "RPT-R11")
        a11 = self.add_anomaly(r11["id"], "ANOM-R11", "R11 失败明细 Q41")

        # 1. 甲请求打包，先收到受理答复（交接查验回执），此时只有 R11 一份依据
        accepted = svc.request_package("Q41", "班务甲", "REQ-Q41-001")
        self.assertTrue(accepted["ok"])
        self.assertFalse(accepted["idem"])
        package = accepted["package"]
        package_id = package["id"]
        receipt_ref = package["receipt_ref"]
        self.assertEqual(package["status"], "已受理")
        self.assertEqual(package["version"], 1)
        self.assertEqual(package["accepted_manifest"]["version_basis_ids"], [q11["id"]])
        self.assertEqual(package["accepted_manifest"]["counts"]["valid_anomalies"], 1)

        # 2. 重发同一打包请求：幂等，沿用原回执，不重复建包
        again = svc.request_package("Q41", "班务甲", "REQ-Q41-001")
        self.assertTrue(again["idem"])
        self.assertEqual(again["package"]["id"], package_id)
        self.assertEqual(again["package"]["receipt_ref"], receipt_ref)

        # 3. 乙随后才补登记 R12 的失败明细（第二份隔离依据 + 报告 + 异常）
        q12 = self.add_quarantine("R12")
        r12 = self.add_report("R12", "RPT-R12")
        a12 = self.add_anomaly(r12["id"], "ANOM-R12", "R12 失败明细 Q41")

        # 4. 未领取不得直接核对
        with self.assertRaises(HTTPException) as err:
            handover_router.submit_acceptance(
                package_id, AcceptanceRequest(worker="接班人乙"))
        self.assertEqual(err.exception.status_code, 409)

        # 5. 接班人领取旧包（默认 accepted 旧证据）
        pickup = svc.pickup(package_id, "接班人乙")
        self.assertFalse(pickup["idem"])
        self.assertEqual(pickup["package"]["status"], "已领取")
        self.assertEqual(pickup["package"]["delivered_version"], 1)
        self.assertIn(EVIDENCE_OLD, pickup["message"])

        # 6. 导出同一份交接文件：旧版本里绝不能混入后来才登记的 R12
        document = svc.download_document(package_id)
        self.assertEqual(document["version"], 1)
        self.assertEqual(document["evidence_generation"], EVIDENCE_OLD)
        basis_refs = [b["登记编号"] for b in document["quarantine_bases"]]
        self.assertEqual(basis_refs, ["QUAR-Q41-R11"])
        self.assertNotIn("QUAR-Q41-R12", basis_refs)
        anomaly_refs = [a["登记编号"] for a in document["valid_anomalies"]]
        self.assertEqual(anomaly_refs, ["ANOM-R11"])
        report_refs = [r["登记编号"] for r in document["source_reports"]]
        self.assertEqual(report_refs, ["RPT-R11"])
        # 交接文件必须打包：留存策略、接受资格、原回执
        self.assertEqual(document["receipt"]["receipt_ref"], receipt_ref)
        self.assertTrue(document["retention_policies"])
        eligibility = document["eligibility"][0]
        self.assertTrue(eligibility["eligible"])
        self.assertEqual(eligibility["report_refs"], ["RPT-R11"])

        # 7. 接班人提交核对，签发唯一接手资格，关联原回执与来源报告
        acceptance = svc.submit_acceptance(package_id, "接班人乙")
        self.assertFalse(acceptance["idem"])
        claim = acceptance["claim"]
        self.assertEqual(claim["evidence_generation"], EVIDENCE_OLD)
        self.assertEqual(claim["source_receipt_ref"], receipt_ref)
        self.assertEqual(claim["verified_basis_ids"], [q11["id"]])
        self.assertEqual(claim["source_reports"], [
            {"report_id": r11["id"], "report_ref": "RPT-R11"}])
        self.assertEqual(acceptance["package"]["status"], "已接班")

        # 8. 重发核对：不增发第二份接手资格，答复说明接手的是旧证据
        resent = svc.submit_acceptance(package_id, "接班人乙")
        self.assertTrue(resent["idem"])
        self.assertEqual(resent["claim"]["claim_ref"], claim["claim_ref"])
        self.assertIn(EVIDENCE_OLD, resent["message"])

        # 9. 正式接班后不能再改版，R12 只能走补审
        with self.assertRaises(HTTPException) as err:
            handover_router.refresh_package(package_id)
        self.assertEqual(err.exception.status_code, 409)

        # 10. 凭原回执办理一轮指定补审，把 R12 正式纳入
        supplement = svc.supplement_review(
            claim["id"], bases=["R12"], supplement_ref="SUP-Q41-R12")
        self.assertFalse(supplement["idem"])
        view = supplement["supplement"]
        self.assertEqual(view["round_no"], 1)
        self.assertEqual(view["basis_ids"], [q12["id"]])
        self.assertEqual(view["anomaly_ids"], [a12["id"]])
        self.assertEqual(view["source_receipt_ref"], receipt_ref)

        # 补审重发幂等
        sup_again = svc.supplement_review(
            claim["id"], bases=["R12"], supplement_ref="SUP-Q41-R12")
        self.assertTrue(sup_again["idem"])
        self.assertEqual(sup_again["supplement"]["id"], view["id"])

        # 第二轮补审（不指定依据则补入全部最新依据）
        second = svc.supplement_review(claim["id"])
        self.assertEqual(second["supplement"]["round_no"], 2)
        self.assertEqual(set(second["supplement"]["basis_ids"]), {q11["id"], q12["id"]})

    # --------------------------------------------- 叙事二：领取前复核，接手追加证据

    def test_refresh_before_pickup_takes_extended_evidence(self):
        self.add_retention()
        q11 = self.add_quarantine("R11")
        r11 = self.add_report("R11", "RPT-R11")
        self.add_anomaly(r11["id"], "ANOM-R11", "R11 失败明细")

        accepted = svc.request_package("Q41", "班务甲", "REQ-Q41-002")
        package_id = accepted["package"]["id"]

        # R12 后登记
        q12 = self.add_quarantine("R12")
        r12 = self.add_report("R12", "RPT-R12")
        self.add_anomaly(r12["id"], "ANOM-R12", "R12 失败明细")

        # 领取前复核：升版，但受理时承诺的第一版旧包保持不变
        refreshed = svc.refresh_package(package_id)
        self.assertEqual(refreshed["package"]["version"], 2)
        self.assertEqual(refreshed["added_bases"], ["QUAR-Q41-R12"])
        self.assertEqual(
            refreshed["package"]["accepted_manifest"]["version_basis_ids"], [q11["id"]])
        self.assertEqual(
            refreshed["package"]["current_manifest"]["version_basis_ids"],
            [q11["id"], q12["id"]])

        # 再次复核无新依据，版本不动
        no_change = svc.refresh_package(package_id)
        self.assertEqual(no_change["package"]["version"], 2)
        self.assertEqual(no_change["added_bases"], [])

        # 领取追加后的一轮正式证据
        pickup = svc.pickup(package_id, "接班人丙", evidence="current")
        self.assertEqual(pickup["package"]["delivered_version"], 2)
        self.assertIn(EVIDENCE_EXTENDED, pickup["message"])

        document = svc.download_document(package_id)
        self.assertEqual(document["version"], 2)
        self.assertEqual(
            sorted(b["登记编号"] for b in document["quarantine_bases"]),
            ["QUAR-Q41-R11", "QUAR-Q41-R12"])

        acceptance = svc.submit_acceptance(package_id, "接班人丙")
        claim = acceptance["claim"]
        self.assertEqual(claim["evidence_generation"], EVIDENCE_EXTENDED)
        self.assertEqual(claim["version"], 2)
        self.assertEqual(set(claim["verified_basis_ids"]), {q11["id"], q12["id"]})

        # 重发核对不增发资格，答复说明接手的是追加后的一轮正式证据
        resent = svc.submit_acceptance(package_id, "接班人丙")
        self.assertTrue(resent["idem"])
        self.assertIn(EVIDENCE_EXTENDED, resent["message"])
        self.assertEqual(resent["claim"]["claim_ref"], claim["claim_ref"])

    # ------------------------------------------------------------- 守卫与过滤

    def test_guards_and_scope_filtering(self):
        # 无留存策略覆盖范围：不允许办理
        with self.assertRaises(HTTPException) as err:
            handover_router.request_package(
                PackageRequest(scope="Q41", worker="甲", request_ref="REQ-GUARD-1"))
        self.assertEqual(err.exception.status_code, 400)

        self.add_retention()
        q11 = self.add_quarantine("R11")
        r11 = self.add_report("R11", "RPT-R11")
        self.add_anomaly(r11["id"], "ANOM-R11", "R11 失败明细")

        # 范围外的隔离依据、报告与异常：主标识不属于 Q41，即便附注误写 Q41 也不能进文件
        q_other, missing = service_for("quarantine").create_entry({
            "任务编号": "T-OTHER",
            "隔离原因": "其他范围校验失败",
            "隔离时间": "2026-12-12 09:00",
            "释放条件": "人工复核",
            "登记编号": "QUAR-T-OTHER",
            "负责人": "其他班",
            "生效版本": "1.0",
            "附注": "Q41 误标",
        })
        self.assertFalse(missing)
        service_for("quarantine").run_action(q_other["id"], "确认隔离")
        q_other = service_for("quarantine").get_entry(q_other["id"])
        self.created["quarantine"].append(q_other["id"])
        r_other, missing = service_for("report").create_entry({
            "任务编号": "T-OTHER",
            "校验行数": "5",
            "通过行数": "4",
            "异常行数": "1",
            "登记编号": "RPT-OTHER",
            "负责人": "其他班",
            "生效版本": "1.0",
            "附注": "范围外报告",
        })
        self.assertFalse(missing)
        service_for("report").run_action(r_other["id"], "签收报告")
        r_other = service_for("report").get_entry(r_other["id"])
        self.created["report"].append(r_other["id"])
        a_other = self.add_anomaly(r_other["id"], "ANOM-OTHER", "范围外异常")

        # 草稿态异常不算有效异常
        a_draft, missing = service_for("anomaly").create_entry({
            "报告编号": str(r11["id"]), "行号": "9", "字段名": "x",
            "异常原因": "未确认异常", "登记编号": "ANOM-DRAFT",
            "负责人": "校验班", "生效版本": "1.0", "附注": "Q41",
        })
        self.assertFalse(missing)
        self.created["anomaly"].append(a_draft["id"])

        accepted = svc.request_package("Q41", "班务甲", "REQ-GUARD-2")
        package_id = accepted["package"]["id"]
        manifest = svc.build_manifest("Q41")
        self.assertEqual(manifest["basis_ids"], [q11["id"]])
        self.assertNotIn(q_other["id"], manifest["basis_ids"])
        anomaly_ids = [a["id"] for a in manifest["valid_anomalies"]]
        self.assertNotIn(a_other["id"], anomaly_ids)
        self.assertNotIn(a_draft["id"], anomaly_ids)

        # 缺少已签收来源报告的依据：接受资格为否
        q_no_report = self.add_quarantine("R77")
        manifest = svc.build_manifest("Q41")
        eligibility_77 = next(
            item for item in manifest["eligibility"]
            if item["quarantine_id"] == q_no_report["id"])
        self.assertFalse(eligibility_77["eligible"])

        # 不存在的交接包
        with self.assertRaises(HTTPException) as err:
            handover_router.get_package(999999)
        self.assertEqual(err.exception.status_code, 404)

        # 非法 evidence 参数
        svc.pickup(package_id, "接班人乙")
        with self.assertRaises(HTTPException) as err:
            handover_router.pickup(
                package_id, PickupRequest(worker="接班人乙", evidence="bogus"))
        self.assertEqual(err.exception.status_code, 400)

        # 已被他人领取
        with self.assertRaises(HTTPException) as err:
            handover_router.pickup(
                package_id, PickupRequest(worker="其他人", evidence="accepted"))
        self.assertEqual(err.exception.status_code, 409)
        # 同一接班人重领：幂等不重发
        again = svc.pickup(package_id, "接班人乙")
        self.assertTrue(again["idem"])

        # 未领取的包不能导出
        accepted2 = svc.request_package("Q41", "班务甲", "REQ-GUARD-3")
        with self.assertRaises(HTTPException) as err:
            handover_router.download_document(accepted2["package"]["id"])
        self.assertEqual(err.exception.status_code, 409)

        # 补审指定了不存在的依据
        svc.submit_acceptance(package_id, "接班人乙")
        with svc._db() as conn:
            claim_row = conn.execute(
                "SELECT id FROM handoff_claims WHERE package_id=?", (package_id,)
            ).fetchone()
        with self.assertRaises(HTTPException) as err:
            handover_router.supplement_review(
                claim_row["id"], SupplementRequest(bases=["NO-SUCH-BASE"]))
        self.assertEqual(err.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
