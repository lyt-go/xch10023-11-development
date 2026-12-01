"""独立回执核对：身份、凭证、迟到补交与并案保留处分的契约测试。

测试直接调用领域函数并使用临时数据库，不依赖 uvicorn；服务之间的结案门控
通过 ``closure_state`` / ``validate_credential`` 验证。
"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app import review
from app.review import ReviewError


class ReviewCentreTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"REVIEW_DB": str(Path(temp) / "review.sqlite3")})
        )
        self.temp = Path(temp)

    # -- helpers ---------------------------------------------------------
    def entry(self, **overrides):
        payload = review.OpinionIn(**overrides)
        return review._submit_opinion(payload)

    def confirmation(self, case_id=1, reviewer="V11", post="独立核对岗"):
        return review.start_confirmation(
            case_id, review.ConfirmationIn(reviewer=reviewer, post=post)
        )

    def expect_error(self, function, status, code=None):
        with self.assertRaises(ReviewError) as caught:
            function()
        self.assertEqual(caught.exception.status_code, status)
        if code:
            self.assertEqual(caught.exception.detail["code"], code)
        return caught.exception

    # -- identity --------------------------------------------------------
    def test_operator_cannot_review_own_submission_via_alias_or_post(self):
        for actor, post in [
            ("U11", "回执经办"),
            ("u11", None),
            ("U-11", None),
            ("U11-D", "副岗"),
            ("U11-D", "回执经办（副岗）"),
        ]:
            with self.subTest(actor=actor, post=post):
                self.expect_error(
                    lambda: self.entry(
                        case_id=1, reviewer=actor, post=post, conclusion="通过"
                    ),
                    403,
                    "self_review_forbidden",
                )
        # 越权尝试不会留下生效意见。
        view = review.application_view("Q11")
        self.assertIsNone(view["effective_opinion"])

    def test_post_must_belong_to_identity(self):
        self.expect_error(
            lambda: self.entry(
                case_id=1, reviewer="V11", post="回执经办", conclusion="通过"
            ),
            403,
            "post_not_owned",
        )
        self.expect_error(
            lambda: self.entry(
                case_id=1, reviewer="U11", post="独立核对岗", conclusion="通过"
            ),
            403,
            "post_not_owned",
        )

    def test_unknown_identity_is_rejected(self):
        self.expect_error(
            lambda: self.entry(reference="Q11", conclusion="通过"),
            401,
            "identity_required",
        )
        self.expect_error(
            lambda: self.entry(reference="Q11", reviewer="X99", conclusion="通过"),
            403,
            "identity_unknown",
        )

    # -- evidence --------------------------------------------------------
    def test_old_acknowledgement_and_supplement_are_separately_queryable(self):
        evidence = review.list_evidence("Q11")
        self.assertEqual([item["kind"] for item in evidence["old_acknowledgements"]], ["签收"])
        self.assertEqual([item["kind"] for item in evidence["supplements"]], ["补交"])
        added = review.add_evidence(
            "Q11", review.EvidenceIn(kind="补交", summary="补交影像", submitted_by="U11")
        )["evidence"]
        evidence = review.list_evidence("Q11")
        self.assertEqual(
            [item["kind"] for item in evidence["old_acknowledgements"]], ["签收"]
        )
        self.assertEqual(len(evidence["supplements"]), 2)
        self.assertIn(added["id"], [item["id"] for item in evidence["supplements"]])

    # -- late supplement meets confirmation ------------------------------
    def test_late_supplement_blocks_stale_confirmation(self):
        confirmation = self.confirmation()
        review.add_evidence(
            "Q11", review.EvidenceIn(kind="补交", summary="迟到补交件", submitted_by="U11")
        )
        error = self.expect_error(
            lambda: self.entry(
                case_id=1,
                reviewer="V11",
                post="独立核对岗",
                conclusion="通过",
                confirmation=confirmation["token"],
            ),
            409,
            "late_evidence",
        )
        self.assertIn(3, error.detail["evidence_ids"])
        self.assertEqual(error.detail["confirmation_version"], 1)
        self.assertGreater(error.detail["current_version"], 1)

    def test_expected_version_conflict_is_reported(self):
        self.expect_error(
            lambda: self.entry(
                case_id=1,
                reviewer="V11",
                post="独立核对岗",
                conclusion="通过",
                expected_version=999,
            ),
            409,
            "case_changed",
        )

    # -- credential ------------------------------------------------------
    def test_closure_requires_credential(self):
        self.expect_error(
            lambda: review.close_receipt("Q11", review.CloseIn()), 409, "credential_required"
        )

    def test_v11_issues_credential_and_closure_follows(self):
        # 争议未清楚时，后续签收不能自行推进。
        self.assertFalse(review.validate_credential("Q11", None)[0])
        self.assertFalse(review.validate_credential("Q11", "not-a-token")[0])
        result = review._submit_opinion(
            review.OpinionIn(case_id=1, reviewer="V11", post="独立核对岗", conclusion="通过")
        )
        self.assertEqual(result["receipt_status"], "已结案")
        token = result["credential"]["token"]
        self.assertTrue(review.validate_credential("Q11", token)[0])
        closed = review.close_receipt("Q11", review.CloseIn(credential=token))
        self.assertTrue(closed["closed"])
        self.assertEqual(closed["credential"]["status"], "有效")

    def test_credential_invalidated_by_late_supplement(self):
        result = review._submit_opinion(
            review.OpinionIn(case_id=1, reviewer="V11", post="独立核对岗", conclusion="通过")
        )
        token = result["credential"]["token"]
        added = review.add_evidence(
            "Q11", review.EvidenceIn(kind="补交", summary="结案后补交", submitted_by="U11")
        )
        self.assertEqual(added["invalidated_credentials"], [token])
        state = review.closure_state("Q11", token)
        self.assertFalse(state["closed"])
        self.assertFalse(state["credential_valid"])
        self.assertEqual(state["status"], "争议中")
        self.expect_error(
            lambda: review.close_receipt("Q11", review.CloseIn(credential=token)),
            409,
            "credential_invalid",
        )

    # -- consolidation ---------------------------------------------------
    def test_consolidation_keeps_sanction_and_evidence(self):
        review.add_evidence(
            "Q11", review.EvidenceIn(kind="补交", summary="迟到补交", submitted_by="U11")
        )
        merged = review.consolidate_case(1, review.ConsolidateIn(case_ids=[2]))
        sanctions = merged["sanctions"]
        self.assertEqual([item["kind"] for item in sanctions], ["书面警告"])
        evidences = {item["id"] for item in merged["evidence"]}
        self.assertTrue({1, 2, 3}.issubset(evidences))
        codes = {item["code"] for item in merged["disputes"]}
        self.assertEqual(codes, {"Q11-D1", "Q11-D2"})
        source = review.get_case(2)
        self.assertEqual(source["state"], "已并入")

    def test_application_view_only_exposes_effective_independent_opinions(self):
        # U11 的尝试被拒绝，申请方看不到任何生效意见。
        self.expect_error(
            lambda: self.entry(
                case_id=1, reviewer="U11", post="回执经办", conclusion="通过"
            ),
            403,
            "self_review_forbidden",
        )
        view = review.application_view("Q11")
        self.assertEqual(view["effective_opinions"], [])
        # V11 通过后只暴露独立岗位的意见。
        review._submit_opinion(
            review.OpinionIn(case_id=1, reviewer="V11", post="独立核对岗", conclusion="通过")
        )
        view = review.application_view("Q11")
        self.assertEqual(len(view["effective_opinions"]), 1)
        opinion = view["effective_opinions"][0]
        self.assertEqual(opinion["subject"], "V11")
        self.assertEqual(opinion["post"], "独立核对岗")
        self.assertTrue(all(item["independently_reviewed"] for item in view["reviewed_evidence"]))
        self.assertEqual(view["status"], "已结案")


if __name__ == "__main__":
    unittest.main()
