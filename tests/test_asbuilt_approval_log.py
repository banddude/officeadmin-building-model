from __future__ import annotations

from oabm.reports.asbuilt_approval_log import (
    FieldRedlineRecord,
    build_asbuilt_approval_register,
)


def test_asbuilt_approval_register_triages_tolerance_and_signoff():
    recs = [
        FieldRedlineRecord(redline_id="RL-1", entity_id="dev:r1", change_kind="relocate", displacement_m=0.18),
        FieldRedlineRecord(redline_id="RL-2", entity_id="dev:r2", change_kind="relocate", displacement_m=0.85),
        FieldRedlineRecord(redline_id="RL-3", entity_id="eq:p1", change_kind="substitute", approved_by="Lead PE"),
    ]
    reg = build_asbuilt_approval_register(recs, auto_accept_tolerance_m=0.30)
    assert reg.auto_accepted_count == 1
    assert reg.approved_count == 1
    assert reg.review_required_count == 1
    assert reg.ready_for_closeout is False
    payload = reg.to_dict()
    assert payload["total_redlines"] == 3
