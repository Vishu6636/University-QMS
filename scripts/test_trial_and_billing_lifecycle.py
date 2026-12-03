#!/usr/bin/env python
"""
scripts/test_trial_and_billing_lifecycle.py

Regression test suite for institutional trial and subscription lifecycle:
  1. Automatic 14-day trial initialization on onboarding/approval.
  2. Immediate expiry at end of trial window + DB status sync to 'expired'.
  3. Super Admin manual extension (add days while active, re-activate after expiry, exact date, manual pause).
  4. Automatic 30-day (1-month) renewal upon recharge after trial/extension ends.
  5. 48-hour grace period preserved for paid active plans only (not trials).
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from models.base import Base
import models.university  # noqa: F401
import models.user  # noqa: F401
import models.ticket  # noqa: F401
import models.kb_document  # noqa: F401
import models.feedback  # noqa: F401
import models.lead  # noqa: F401
import models.audit_log  # noqa: F401
import models.student_query_log  # noqa: F401
import models.platform_complaint  # noqa: F401
from models.university import University

try:
    from services.billing import (
        start_trial_period,
        extend_university_access,
        expire_university_access,
        extend_subscription,
        is_subscription_active,
        sync_expired_status,
        get_subscription_summary,
    )
except ModuleNotFoundError:
    import importlib.util

    _billing_path = os.path.join(os.path.dirname(__file__), "..", "services", "billing.py")
    _spec = importlib.util.spec_from_file_location("billing_direct", _billing_path)
    _billing_mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_billing_mod)
    start_trial_period = _billing_mod.start_trial_period
    extend_university_access = _billing_mod.extend_university_access
    expire_university_access = _billing_mod.expire_university_access
    extend_subscription = _billing_mod.extend_subscription
    is_subscription_active = _billing_mod.is_subscription_active
    sync_expired_status = _billing_mod.sync_expired_status
    get_subscription_summary = _billing_mod.get_subscription_summary


class TestTrialAndBillingLifecycle(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        self.db = Session()
        self.uni = University(
            name="Test Institute",
            slug="test-institute",
            department_list='["Admissions"]',
            status="approved",
        )
        self.db.add(self.uni)
        self.db.commit()
        self.db.refresh(self.uni)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_14_day_trial_start_and_exact_expiry(self):
        start_trial_period(self.db, self.uni, days=14)
        self.assertEqual(self.uni.subscription_status, "trial")
        self.assertEqual(self.uni.subscription_plan, "14-Day Free Trial")
        self.assertTrue(is_subscription_active(self.uni))
        summary = get_subscription_summary(self.uni)
        self.assertEqual(summary["status_label"], "Active Trial")
        self.assertEqual(summary["days_left"], 14)

        # Simulate 14 days elapsed (1 hour past expiry) -> trials have 0 grace days
        past = datetime.now(timezone.utc) - timedelta(hours=1)
        self.uni.trial_ends_at = past
        self.uni.subscription_expires_at = past
        self.db.commit()

        self.assertFalse(is_subscription_active(self.uni))
        transitioned = sync_expired_status(self.db, self.uni)
        self.assertTrue(transitioned)
        self.assertEqual(self.uni.subscription_status, "expired")
        expired_summary = get_subscription_summary(self.uni)
        self.assertEqual(expired_summary["status_label"], "Paused")
        self.assertFalse(expired_summary["is_active"])
        self.assertEqual(expired_summary["days_left"], 0)

    def test_super_admin_manual_extend_pause_and_post_trial_recharge(self):
        start_trial_period(self.db, self.uni, days=14)

        # Expire trial first
        past = datetime.now(timezone.utc) - timedelta(days=1)
        self.uni.trial_ends_at = past
        self.uni.subscription_expires_at = past
        self.db.commit()
        sync_expired_status(self.db, self.uni)
        self.assertFalse(is_subscription_active(self.uni))

        # Super Admin extends expired trial by +7 days
        extend_university_access(self.db, self.uni.id, add_days=7, mode="trial")
        self.db.refresh(self.uni)
        self.assertEqual(self.uni.subscription_status, "trial")
        self.assertTrue(is_subscription_active(self.uni))
        self.assertEqual(get_subscription_summary(self.uni)["days_left"], 7)

        # Super Admin adds another +5 days while still active -> stacks to ~12 days
        extend_university_access(self.db, self.uni.id, add_days=5, mode="trial")
        self.db.refresh(self.uni)
        self.assertEqual(get_subscription_summary(self.uni)["days_left"], 12)

        # Super Admin sets exact end date in active mode
        target = datetime.now(timezone.utc) + timedelta(days=10)
        extend_university_access(self.db, self.uni.id, exact_end_date=target, mode="active")
        self.db.refresh(self.uni)
        self.assertEqual(self.uni.subscription_status, "active")
        self.assertTrue(is_subscription_active(self.uni))

        # Super Admin manually pauses/ends access
        expire_university_access(self.db, self.uni.id)
        self.db.refresh(self.uni)
        self.assertEqual(self.uni.subscription_status, "expired")
        self.assertFalse(is_subscription_active(self.uni))

        # Recharge completes -> auto-renewed for 30 days (1 month) from today
        extend_subscription(self.db, self.uni.id, days=30, plan_name="Starter Plan", payment_id="pay_abc")
        self.db.refresh(self.uni)
        self.assertEqual(self.uni.subscription_status, "active")
        self.assertEqual(self.uni.subscription_plan, "Starter Plan")
        self.assertTrue(is_subscription_active(self.uni))
        self.assertEqual(get_subscription_summary(self.uni)["days_left"], 30)

    def test_paid_active_grace_period_then_pause(self):
        now = datetime.now(timezone.utc)
        self.uni.subscription_status = "active"
        self.uni.subscription_plan = "Starter Plan"
        self.uni.subscription_expires_at = now - timedelta(days=1)
        self.db.commit()

        # Within 48-hour AutoPay settlement grace window -> still active
        self.assertTrue(is_subscription_active(self.uni))
        self.assertEqual(get_subscription_summary(self.uni)["status_label"], "Grace Period")
        self.assertFalse(sync_expired_status(self.db, self.uni))

        # Past 48-hour grace window -> paused and synced to 'expired'
        self.uni.subscription_expires_at = now - timedelta(days=3)
        self.db.commit()
        self.assertFalse(is_subscription_active(self.uni))
        self.assertTrue(sync_expired_status(self.db, self.uni))
        self.assertEqual(self.uni.subscription_status, "expired")


if __name__ == "__main__":
    unittest.main(verbosity=2)
