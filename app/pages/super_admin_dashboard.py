# app/pages/super_admin_dashboard.py
"""
Super Admin Dashboard.
Allows managing onboarding requests and viewing cross-tenant usage metrics.
"""

import streamlit as st
import pandas as pd
import json
from datetime import datetime, time, timedelta, timezone
from sqlalchemy.orm import Session
from sqlalchemy import func
from models.university import University
from models.user import User, UserRole
from models.ticket import Ticket
from models.audit_log import AuditLog
from services.audit_service import AuditService
from services.billing import (
    start_trial_period,
    extend_university_access,
    expire_university_access,
    get_subscription_summary,
    sync_expired_status,
)
from utils.timezone import IST, to_ist


def _log_and_apply_access_change(
    db: Session,
    current_user: User,
    target_uni: University,
    *,
    action: str,
    note: str = "",
    add_days: int | None = None,
    exact_end_date: datetime | None = None,
    mode: str = "trial",
) -> None:
    """Shared helper to extend or pause an institution's trial/plan and write an audit log."""
    if action == "expire":
        updated = expire_university_access(db, target_uni.id)
        audit_action = "subscription_expired_manually"
        success_msg = f"Paused access for **{target_uni.name}**. Recharge is now required to resume AI queries."
    else:
        updated = extend_university_access(
            db,
            target_uni.id,
            add_days=add_days,
            exact_end_date=exact_end_date,
            mode=mode,
        )
        audit_action = "trial_extended" if mode == "trial" else "subscription_extended"
        new_expiry_ist = to_ist(updated.subscription_expires_at).strftime("%d %b %Y, %I:%M %p IST") if updated and updated.subscription_expires_at else "—"
        label = "Trial period" if mode == "trial" else "Active subscription"
        success_msg = f"{label} updated for **{target_uni.name}**. Valid until **{new_expiry_ist}**."

    if updated:
        AuditService.log(
            db,
            university_id=updated.id,
            actor_user_id=current_user.id,
            action=audit_action,
            target_type="University",
            target_id=updated.id,
            details={
                "university_name": updated.name,
                "mode": mode if action != "expire" else "expired",
                "add_days": add_days,
                "expires_at": updated.subscription_expires_at.isoformat() if updated.subscription_expires_at else None,
                "note": note.strip() or None,
            },
        )
        st.success(success_msg)
        st.rerun()


def _render_subscriptions_tab(db: Session, current_user: User) -> None:
    """Super Admin control panel for monitoring and manually extending trials/plans."""
    st.markdown("<h3>Trials & Subscription Control</h3>", unsafe_allow_html=True)
    st.markdown(
        "<p style='color:#6B6B6B; font-size:14px; margin-bottom: 1.25rem;'>"
        "New institutions automatically receive a 14-day free trial upon approval. "
        "Extend any institution's trial or active period below, or pause access when needed."
        "</p>",
        unsafe_allow_html=True,
    )

    approved_unis = (
        db.query(University)
        .filter(University.status == "approved")
        .order_by(University.name)
        .all()
    )

    if not approved_unis:
        st.info("No approved institutions found yet.")
        return

    rows = []
    summaries: dict[int, dict] = {}
    active_trials = 0
    paid_active = 0
    paused_count = 0

    for u in approved_unis:
        sync_expired_status(db, u)
        info = get_subscription_summary(u)
        summaries[u.id] = info
        if not info["is_active"]:
            paused_count += 1
        elif info["raw_status"] == "trial":
            active_trials += 1
        else:
            paid_active += 1

        exp_ist = to_ist(info["expires_at"]).strftime("%d %b %Y, %I:%M %p") if info.get("expires_at") else "—"
        rows.append({
            "Institution": u.name,
            "Plan": info["plan_name"],
            "Status": info["status_label"],
            "Expires (IST)": exp_ist,
            "Days Left": info["days_left"],
            "Auto-Pay": "Yes" if info["has_autopay"] else "No",
        })

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        st.metric("Active Trials", active_trials)
    with c2:
        st.metric("Paid Active", paid_active)
    with c3:
        st.metric("Paused / Expired", paused_count)
    with c4:
        st.metric("Approved Total", len(approved_unis))

    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    st.markdown("<hr style='border:0; border-top:1px solid #E5E5E5; margin: 1.5rem 0;'>", unsafe_allow_html=True)
    st.markdown("<h4>Manage Institution Trial / Time Period</h4>", unsafe_allow_html=True)

    uni_options = {
        f"{u.name} ({summaries[u.id]['status_label']} • {summaries[u.id]['days_left']}d left)": u
        for u in approved_unis
    }
    selected_label = st.selectbox(
        "Select Institution",
        options=list(uni_options.keys()),
        key="super_admin_sub_uni_select",
    )
    selected_uni = uni_options[selected_label]
    sel_info = summaries[selected_uni.id]
    sel_exp_ist = to_ist(sel_info["expires_at"]).strftime("%d %b %Y, %I:%M %p IST") if sel_info.get("expires_at") else "—"

    st.markdown(
        f"<div class='uqms-card'>"
        f"<div style='display:flex; justify-content:space-between; align-items:center;'>"
        f"<h4 style='margin:0;'>{selected_uni.name}</h4>"
        f"<span style='padding:4px 10px; border-radius:9999px; font-size:12px; font-weight:500; {sel_info['badge_style']}'>{sel_info['status_label']}</span>"
        f"</div>"
        f"<p style='margin:8px 0 2px 0; color:#52525B; font-size:13px;'>"
        f"<b>Plan:</b> {sel_info['plan_name']} &bull; <b>Expires:</b> {sel_exp_ist} &bull; <b>Remaining:</b> {sel_info['days_left']} day(s)"
        f"</p>"
        f"</div>",
        unsafe_allow_html=True,
    )

    st.markdown("<p style='font-size:13px; color:#6B6B6B; margin-bottom:0.5rem;'><b>Quick Actions</b></p>", unsafe_allow_html=True)
    q1, q2, q3, q4 = st.columns(4)
    with q1:
        if st.button("+7 Days Trial", key=f"btn_ext_7_{selected_uni.id}", use_container_width=True):
            _log_and_apply_access_change(db, current_user, selected_uni, action="extend", add_days=7, mode="trial", note="Quick +7d trial extension")
    with q2:
        if st.button("+14 Days Trial", key=f"btn_ext_14_{selected_uni.id}", use_container_width=True):
            _log_and_apply_access_change(db, current_user, selected_uni, action="extend", add_days=14, mode="trial", note="Quick +14d trial extension")
    with q3:
        if st.button("+30 Days Active (1 Mo)", key=f"btn_ext_30_{selected_uni.id}", use_container_width=True):
            _log_and_apply_access_change(db, current_user, selected_uni, action="extend", add_days=30, mode="active", note="Quick +30d active extension")
    with q4:
        if st.button("End / Pause Now", key=f"btn_expire_now_{selected_uni.id}", use_container_width=True):
            _log_and_apply_access_change(db, current_user, selected_uni, action="expire", note="Manual pause from Super Admin Console")

    st.markdown("<div class='uqms-card' style='margin-top: 1rem;'>", unsafe_allow_html=True)
    st.write("#### Custom Trial / Validity Extension")
    action_type = st.selectbox(
        "Adjustment Mode",
        options=[
            "Extend Trial Period (+N days)",
            "Extend Active Plan (+N days)",
            "Set Exact Trial End Date",
            "Set Exact Active End Date",
        ],
        key=f"custom_mode_{selected_uni.id}",
    )

    with st.form(f"custom_trial_form_{selected_uni.id}"):
        custom_days = None
        custom_date = None
        if "+N days" in action_type:
            custom_days = st.number_input(
                "Days to Add",
                min_value=1,
                max_value=365,
                value=7,
                step=1,
                help="Adds days onto the current expiry if still active, or from today if already expired.",
            )
        else:
            default_date = (to_ist(sel_info["expires_at"]) or datetime.now(IST)).date()
            if default_date < datetime.now(IST).date():
                default_date = datetime.now(IST).date() + timedelta(days=7)
            custom_date = st.date_input(
                "New Expiry Date (valid until 11:59 PM IST on selected date)",
                value=default_date,
                min_value=datetime.now(IST).date(),
            )

        reason_note = st.text_input(
            "Reason / Note (optional, saved in audit log)",
            placeholder="e.g. Extended pilot for admission season / offline payment",
        )
        submit_custom = st.form_submit_button("Apply Changes", use_container_width=True)

    if submit_custom:
        mode = "trial" if "Trial" in action_type else "active"
        if custom_date is not None:
            end_dt_ist = datetime.combine(custom_date, time(23, 59, 59), tzinfo=IST)
            _log_and_apply_access_change(
                db,
                current_user,
                selected_uni,
                action="extend",
                exact_end_date=end_dt_ist.astimezone(timezone.utc),
                mode=mode,
                note=reason_note,
            )
        else:
            _log_and_apply_access_change(
                db,
                current_user,
                selected_uni,
                action="extend",
                add_days=int(custom_days),
                mode=mode,
                note=reason_note,
            )
    st.markdown("</div>", unsafe_allow_html=True)


def render(db: Session, current_user: User) -> None:
    st.markdown("<h2>Super Admin Console</h2>", unsafe_allow_html=True)
    st.markdown(
        "<p style='color:#6B6B6B; font-size:14px; margin-bottom: 1.5rem;'>"
        "Manage institution onboarding requests and view global platform activity."
        "</p>",
        unsafe_allow_html=True,
    )

    tab_pending, tab_all, tab_subs, tab_add_admin, tab_analytics, tab_complaints, tab_settings, tab_audit = st.tabs([
        "Pending Requests",
        "All Institutions",
        "Trials & Billing",
        "Add Admin",
        "Platform Analytics",
        "Platform Complaints",
        "Console Settings",
        "Audit Log",
    ])

    # ── TAB 1: PENDING REQUESTS ───────────────────────────────────────────────
    with tab_pending:
        pending_unis = (
            db.query(University)
            .filter(University.status == "pending")
            .order_by(University.created_at.desc())
            .all()
        )

        if not pending_unis:
            st.info("No pending onboarding requests.")
        else:
            for uni in pending_unis:
                # Query admin account created for this university
                admin = (
                    db.query(User)
                    .filter(User.university_id == uni.id, User.role == UserRole.admin)
                    .first()
                )

                admin_name = admin.name if admin else "N/A"
                admin_email = admin.email if admin else "N/A"

                # Render Card
                st.markdown(
                    f"<div class='uqms-card'>"
                    f"<h3 style='margin-top:0;'>{uni.name}</h3>"
                    f"<p style='margin: 4px 0; color:#6B6B6B;'><b>Slug:</b> {uni.slug}</p>"
                    f"<p style='margin: 4px 0; color:#6B6B6B;'><b>Administrator:</b> {admin_name} ({admin_email})</p>"
                    f"<p style='margin: 4px 0; color:#6B6B6B;'><b>Requested At:</b> {to_ist(uni.created_at).strftime('%Y-%m-%d %H:%M:%S')}</p>"
                    f"<p style='margin: 4px 0; color:#6B6B6B;'><b>Departments:</b> {', '.join(uni.departments) or 'None specified'}</p>"
                    f"</div>",
                    unsafe_allow_html=True
                )

                col1, col2 = st.columns([1, 4])
                with col1:
                    if st.button("Approve", key=f"btn_app_{uni.id}", use_container_width=True):
                        try:
                            uni.status = "approved"
                            if not uni.trial_ends_at:
                                start_trial_period(db, uni, days=14, commit=False)
                            db.commit()
                            AuditService.log(db,
                                university_id=uni.id,
                                actor_user_id=current_user.id,
                                action="admin_approval",
                                target_type="University",
                                target_id=uni.id,
                                details={
                                    "university_name": uni.name,
                                    "trial_ends_at": uni.trial_ends_at.isoformat() if uni.trial_ends_at else None,
                                },
                            )
                            st.success(f"Approved {uni.name}! 14-day free trial started automatically.")
                            st.rerun()
                        except Exception as e:
                            db.rollback()
                            st.error(f"Approval failed: {e}")
                with col2:
                    with st.expander("Reject Onboarding Request"):
                        reason = st.text_input(
                            "Rejection Reason (optional)",
                            placeholder="e.g. Invalid domain/email pattern",
                            key=f"reason_{uni.id}"
                        )
                        if st.button("Confirm Rejection", key=f"btn_rej_{uni.id}", type="primary"):
                            try:
                                uni.status = "rejected"
                                uni.rejection_reason = reason.strip() if reason.strip() else None
                                db.commit()
                                AuditService.log(db,
                                    university_id=uni.id,
                                    actor_user_id=current_user.id,
                                    action="admin_rejection",
                                    target_type="University",
                                    target_id=uni.id,
                                    details={"university_name": uni.name, "reason": uni.rejection_reason},
                                )
                                st.success(f"Rejected onboarding request for {uni.name}.")
                                st.rerun()
                            except Exception as e:
                                db.rollback()
                                st.error(f"Rejection failed: {e}")
                st.markdown("<hr style='border:0; border-top:1px solid #E5E5E5; margin: 1.5rem 0;'>", unsafe_allow_html=True)

    # ── TAB 2: ALL INSTITUTIONS ───────────────────────────────────────────────
    with tab_all:
        status_filter = st.selectbox(
            "Filter by Status",
            options=["All", "Approved", "Pending", "Rejected"],
            index=0
        )

        query = db.query(University)
        if status_filter != "All":
            query = query.filter(University.status == status_filter.lower())
        
        unis = query.order_by(University.name).all()

        if not unis:
            st.info(f"No universities found with status '{status_filter}'.")
        else:
            for uni in unis:
                admin = (
                    db.query(User)
                    .filter(User.university_id == uni.id, User.role == UserRole.admin)
                    .first()
                )
                admin_name = admin.name if admin else "N/A"
                admin_email = admin.email if admin else "N/A"

                badge_class = f"badge-{uni.status}"
                # custom styling in main.py does not define badge-pending/approved/rejected,
                # let's define inline style or classes helper
                if uni.status == "approved":
                    badge_style = "background-color: #DCFCE7; color: #16A34A; border: 1px solid #BBF7D0;"
                elif uni.status == "pending":
                    badge_style = "background-color: #FEF3C7; color: #D97706; border: 1px solid #FDE68A;"
                else:
                    badge_style = "background-color: #FEE2E2; color: #DC2626; border: 1px solid #FCA5A5;"

                sub_line = ""
                if uni.status == "approved":
                    sync_expired_status(db, uni)
                    sub_info = get_subscription_summary(uni)
                    sub_line = (
                        f"<p style='margin: 4px 0 0 0; font-size:13px; color:#52525B;'>"
                        f"<b>Plan:</b> {sub_info['plan_name']} &bull; "
                        f"<b>Access:</b> {sub_info['status_label']} &bull; "
                        f"<b>Expires:</b> {sub_info['next_due_date_short']} ({sub_info['days_left']}d left)"
                        f"</p>"
                    )
                st.markdown(
                    f"<div class='uqms-card'>"
                    f"<div style='display:flex; justify-content:space-between; align-items:center;'>"
                    f"<h3 style='margin:0;'>{uni.name}</h3>"
                    f"<span class='badge' style='{badge_style}'>{uni.status.upper()}</span>"
                    f"</div>"
                    f"<p style='margin: 6px 0 2px 0; color:#6B6B6B;'><b>Slug:</b> {uni.slug} &bull; <b>Admin:</b> {admin_name} ({admin_email})</p>"
                    f"{sub_line}",
                    unsafe_allow_html=True
                )
                if uni.status == "rejected" and uni.rejection_reason:
                    st.markdown(
                        f"<p style='margin: 4px 0 0 0; font-size:13px; color:#DC2626;'><b>Rejection Reason:</b> {uni.rejection_reason}</p>",
                        unsafe_allow_html=True
                    )
                st.markdown("</div>", unsafe_allow_html=True)

                # Delete Controls with Confirmation
                with st.expander(f"⚠️ Delete {uni.name}"):
                    st.warning(
                        "**Warning:** Deleting this institution will permanently remove its database record, "
                        "and cascade-delete all associated students, admins, tickets, documents, and leads. "
                        "This action cannot be undone."
                    )
                    confirm_input = st.text_input(
                        f"Type '{uni.slug}' to confirm deletion:",
                        key=f"del_confirm_{uni.id}"
                    )
                    
                    if st.button(f"Permanently Delete {uni.name}", key=f"del_btn_{uni.id}", type="primary", disabled=(confirm_input != uni.slug)):
                        try:
                            # 1. Null out foreign key relations in AuditLog before deleting to avoid constraint violations.
                            db.query(AuditLog).filter(AuditLog.university_id == uni.id).update(
                                {AuditLog.university_id: None}, synchronize_session=False
                            )
                            
                            user_ids = [u.id for u in db.query(User).filter(User.university_id == uni.id).all()]
                            if user_ids:
                                db.query(AuditLog).filter(AuditLog.actor_user_id.in_(user_ids)).update(
                                    {AuditLog.actor_user_id: None}, synchronize_session=False
                                )
                            db.commit()

                            # 2. Try to clean up ChromaDB collection
                            try:
                                from services.kb_service import _get_chroma_client
                                client = _get_chroma_client()
                                collection_name = f"university_{uni.id}"
                                client.delete_collection(name=collection_name)
                            except Exception:
                                # Non-blocking if collection doesn't exist or Chroma is offline
                                pass

                            # 3. Log deletion audit event before committing university delete
                            AuditService.log(
                                db,
                                university_id=None,
                                actor_user_id=current_user.id,
                                action="delete_institution",
                                target_type="University",
                                target_id=uni.id,
                                details={"university_name": uni.name, "slug": uni.slug},
                            )

                            # 4. Perform database deletion (cascades to users, tickets, leads, etc.)
                            db.delete(uni)
                            db.commit()

                            st.success(f"Successfully deleted {uni.name} and all associated data.")
                            st.rerun()
                        except Exception as e:
                            db.rollback()
                            st.error(f"Failed to delete university: {e}")

                st.markdown("<hr style='border:0; border-top:1px solid #E5E5E5; margin: 1.5rem 0;'>", unsafe_allow_html=True)

    # ── TAB 3: TRIALS & BILLING ───────────────────────────────────────────────
    with tab_subs:
        _render_subscriptions_tab(db, current_user)

    # ── TAB 4: ADD ADMIN ──────────────────────────────────────────────────────
    with tab_add_admin:
        st.markdown("<h3>Create Additional Admin</h3>", unsafe_allow_html=True)
        st.markdown(
            "<p style='color:#6B6B6B; font-size:14px; margin-bottom: 1.5rem;'>"
            "Manually add an administrator account to an already-approved university."
            "</p>",
            unsafe_allow_html=True,
        )

        # Fetch only approved universities
        approved_unis = (
            db.query(University)
            .filter(University.status == "approved")
            .order_by(University.name)
            .all()
        )

        if not approved_unis:
            st.info("No approved universities found. Approve an institution first from the Pending Requests tab.")
        else:
            # Search / filter approved universities
            search_term = st.text_input(
                "Search University",
                placeholder="Type to filter approved institutions…",
                key="add_admin_search"
            )
            filtered_unis = [
                u for u in approved_unis
                if search_term.strip().lower() in u.name.lower()
            ] if search_term.strip() else approved_unis

            if not filtered_unis:
                st.warning(f"No approved university matches \"{search_term}\".")
            else:
                uni_options = {u.name: u for u in filtered_unis}
                selected_name = st.selectbox(
                    "Select University",
                    options=list(uni_options.keys()),
                    key="add_admin_uni_select"
                )
                selected_uni = uni_options[selected_name]

                # Show existing admins for context
                existing_admins = (
                    db.query(User)
                    .filter(User.university_id == selected_uni.id, User.role == UserRole.admin)
                    .order_by(User.name)
                    .all()
                )
                if existing_admins:
                    st.markdown(
                        f"<div class='uqms-card' style='margin-bottom: 1rem;'>"
                        f"<p style='margin:0 0 6px 0; font-weight:600; font-size:14px;'>Existing Admins ({len(existing_admins)})</p>"
                        f"</div>",
                        unsafe_allow_html=True
                    )
                    for a in existing_admins:
                        st.markdown(
                            f"<div class='uqms-card' style='margin-bottom: 0.2rem; padding: 0.5rem 1rem;'>"
                            f"<b style='font-size:14px;'>{a.name}</b> &bull; <code style='font-size:12px;'>{a.email}</code>"
                            f"</div>",
                            unsafe_allow_html=True
                        )
                        with st.expander(f"Remove {a.name}"):
                            st.warning(f"Are you sure you want to permanently remove admin account **{a.name}** ({a.email})?")
                            confirm_email = st.text_input(
                                f"Type '{a.email}' to confirm removal:",
                                key=f"confirm_email_{a.id}"
                            )
                            if st.button(f"Permanently Remove {a.name}", key=f"btn_rem_admin_{a.id}", type="primary", disabled=(confirm_email != a.email)):
                                try:
                                    # 1. Null out actor_user_id in AuditLog for this specific admin user to avoid constraint violations.
                                    db.query(AuditLog).filter(AuditLog.actor_user_id == a.id).update(
                                        {AuditLog.actor_user_id: None}, synchronize_session=False
                                    )
                                    db.commit()
                                    
                                    # 2. Log removal event in AuditLog
                                    AuditService.log(
                                        db,
                                        university_id=selected_uni.id,
                                        actor_user_id=current_user.id,
                                        action="remove_admin",
                                        target_type="User",
                                        target_id=a.id,
                                        details={"admin_name": a.name, "admin_email": a.email, "university_name": selected_uni.name},
                                    )
                                    
                                    # 3. Delete the admin user
                                    db.delete(a)
                                    db.commit()
                                    
                                    st.success(f"Successfully removed admin {a.name}!")
                                    st.rerun()
                                except Exception as e:
                                    db.rollback()
                                    st.error(f"Failed to remove admin: {e}")
                else:
                    st.caption("ℹ️ This university currently has no admin accounts.")

                # Department options from the university's configured departments
                dept_options = selected_uni.departments or []

                # Form to create a new admin
                st.markdown("<div class='uqms-card'>", unsafe_allow_html=True)
                st.write("#### New Admin Details")

                with st.form("add_admin_form", clear_on_submit=True):
                    admin_name = st.text_input("Full Name", placeholder="e.g. Dr. Jane Smith", key="new_admin_name")
                    admin_email = st.text_input("Email Address", placeholder="e.g. jane.smith@university.edu", key="new_admin_email")
                    admin_password = st.text_input("Temporary Password", type="password", placeholder="Minimum 6 characters", key="new_admin_pass")
                    admin_password_confirm = st.text_input("Confirm Password", type="password", placeholder="••••••••", key="new_admin_pass_confirm")

                    if dept_options:
                        admin_dept = st.selectbox("Department (optional)", options=["— None —"] + dept_options, key="new_admin_dept")
                        admin_dept = None if admin_dept == "— None —" else admin_dept
                    else:
                        admin_dept = None
                        st.caption("No departments configured for this university.")

                    submit_admin = st.form_submit_button("Create Admin Account", use_container_width=True)

                if submit_admin:
                    errors = []
                    if not admin_name or not admin_name.strip():
                        errors.append("Full Name is required.")
                    if not admin_email or not admin_email.strip():
                        errors.append("Email Address is required.")
                    elif "@" not in admin_email or "." not in admin_email.split("@")[-1]:
                        errors.append("Invalid email address format.")
                    if not admin_password:
                        errors.append("Temporary Password is required.")
                    elif len(admin_password) < 8:
                        errors.append("Password must be at least 8 characters.")
                    elif not any(ch.isdigit() for ch in admin_password):
                        errors.append("Password must contain at least one number.")
                    elif admin_password != admin_password_confirm:
                        errors.append("Passwords do not match.")

                    if errors:
                        for e in errors:
                            st.error(f"{e}")
                    else:
                        from services.auth_service import AuthService
                        auth_svc = AuthService(db)
                        try:
                            # Pre-check: email already taken in this university?
                            if auth_svc.check_email_exists(selected_uni.id, admin_email.strip()):
                                st.error(
                                    "This email is already registered. "
                                    "Please sign in instead, or use a different email."
                                )
                            else:
                                new_admin = auth_svc.register_user(
                                    university_id=selected_uni.id,
                                    name=admin_name.strip(),
                                    email=admin_email.strip().lower(),
                                    password=admin_password,
                                    role=UserRole.admin,
                                    department=admin_dept,
                                )
                                st.success(
                                    f"Admin account created for **{new_admin.name}** "
                                    f"({new_admin.email}) at **{selected_uni.name}**."
                                )
                                AuditService.log(db,
                                    university_id=selected_uni.id,
                                    actor_user_id=current_user.id,
                                    action="admin_created",
                                    target_type="User",
                                    target_id=new_admin.id,
                                    details={"name": new_admin.name, "email": new_admin.email},
                                )
                                st.info("The new admin can now sign in with the temporary password provided.")
                                st.rerun()
                        except Exception:
                            st.error("Something went wrong creating the admin account. Please try again.")

                st.markdown("</div>", unsafe_allow_html=True)

    # ── TAB 4: PLATFORM ANALYTICS ─────────────────────────────────────────────
    with tab_analytics:
        all_unis = db.query(University).order_by(University.name).all()
        
        if not all_unis:
            st.info("No institutions onboarded.")
        else:
            analytics_data = []
            for uni in all_unis:
                student_count = (
                    db.query(User)
                    .filter(User.university_id == uni.id, User.role == UserRole.student)
                    .count()
                )
                ticket_count = (
                    db.query(Ticket)
                    .filter(Ticket.university_id == uni.id)
                    .count()
                )

                # Compute last activity date
                max_ticket = db.query(func.max(Ticket.created_at)).filter(Ticket.university_id == uni.id).scalar()
                max_user = db.query(func.max(User.created_at)).filter(User.university_id == uni.id).scalar()
                dates = [d for d in [max_ticket, max_user, uni.created_at] if d is not None]
                last_act = max(dates) if dates else uni.created_at
                last_act_str = to_ist(last_act).strftime("%Y-%m-%d %H:%M")

                analytics_data.append({
                    "University Name": uni.name,
                    "Status": uni.status.upper(),
                    "Student Count": student_count,
                    "Ticket Count": ticket_count,
                    "Last Activity": last_act_str
                })

            df = pd.DataFrame(analytics_data)
            
            # Show Metrics Summaries
            c1, c2, c3 = st.columns(3)
            with c1:
                st.metric("Total Institutions", len(all_unis))
            with c2:
                total_students = db.query(User).filter(User.role == UserRole.student).count()
                st.metric("Total Registered Students", total_students)
            with c3:
                total_tickets = db.query(Ticket).count()
                st.metric("Total Support Tickets", total_tickets)

            st.markdown("<h3>Institutional Health & Usage Overview</h3>", unsafe_allow_html=True)
            st.dataframe(df, use_container_width=True, hide_index=True)

    # ── TAB 5: PLATFORM COMPLAINTS ────────────────────────────────────────────
    with tab_complaints:
        st.markdown("<h3>Platform Complaints</h3>", unsafe_allow_html=True)
        st.markdown(
            "<p style='color:#6B6B6B; font-size:14px; margin-bottom: 1.5rem;'>"
            "Cross-tenant issues and bug reports raised by institution admins."
            "</p>",
            unsafe_allow_html=True,
        )

        from models.platform_complaint import PlatformComplaint, ComplaintStatus
        from models.user import User as UserModel

        comp_status_filter = st.selectbox(
            "Filter by Complaint Status",
            options=["All", "Open", "In Progress", "Resolved"],
            index=0,
            key="comp_status_filter",
        )

        comp_query = db.query(PlatformComplaint)
        if comp_status_filter != "All":
            comp_query = comp_query.filter(PlatformComplaint.status == comp_status_filter.lower().replace(" ", "_"))

        complaints = comp_query.order_by(PlatformComplaint.created_at.desc()).all()

        if not complaints:
            st.info(f"No platform complaints found{' matching status ' + comp_status_filter if comp_status_filter != 'All' else ''}.")
        else:
            for comp in complaints:
                uni_name = comp.university.name if comp.university else "System Console"
                raiser = db.query(UserModel).filter(UserModel.id == comp.raised_by_user_id).first()
                raiser_name = raiser.name if raiser else "Unknown Admin"
                raiser_email = raiser.email if raiser else "—"

                if comp.status == ComplaintStatus.open:
                    badge_style = "background-color: #FEF3C7; color: #D97706; border: 1px solid #FDE68A;"
                elif comp.status == ComplaintStatus.in_progress:
                    badge_style = "background-color: #DBEAFE; color: #2563EB; border: 1px solid #BFDBFE;"
                else:
                    badge_style = "background-color: #DCFCE7; color: #16A34A; border: 1px solid #BBF7D0;"

                st.markdown(
                    f"<div class='uqms-card'>"
                    f"<div style='display:flex; justify-content:space-between; align-items:center;'>"
                    f"<h4 style='margin:0; color:#18181B;'>{comp.subject}</h4>"
                    f"<span class='badge' style='{badge_style}'>{comp.status.value.upper()}</span>"
                    f"</div>"
                    f"<p style='margin: 6px 0; font-size:13px; color:#6B6B6B;'>"
                    f"<b>Institution:</b> {uni_name} &bull; <b>Raised By:</b> {raiser_name} ({raiser_email}) &bull; "
                    f"<b>Date:</b> {to_ist(comp.created_at).strftime('%Y-%m-%d %H:%M')}"
                    f"</p>"
                    f"<p style='margin: 8px 0 0 0; font-size:14px; color:#27272A; white-space: pre-wrap;'>{comp.message}</p>"
                    f"</div>",
                    unsafe_allow_html=True,
                )

                # Status update form
                col_status, col_btn = st.columns([2, 1])
                with col_status:
                    selected_status = st.selectbox(
                        "Update Status",
                        options=[e.value for e in ComplaintStatus],
                        index=[e.value for e in ComplaintStatus].index(comp.status.value),
                        key=f"status_select_{comp.id}",
                        format_func=lambda x: x.replace("_", " ").title(),
                    )
                with col_btn:
                    st.markdown("<div style='margin-top: 28px;'></div>", unsafe_allow_html=True)
                    if st.button("Save Status", key=f"btn_save_comp_status_{comp.id}", use_container_width=True):
                        try:
                            comp.status = ComplaintStatus(selected_status)
                            if selected_status == "resolved":
                                comp.resolved_at = datetime.now(timezone.utc)
                            else:
                                comp.resolved_at = None
                            db.commit()
                            st.success(f"Updated complaint #{comp.id} status to '{selected_status.replace('_', ' ').title()}'.")
                            st.rerun()
                        except Exception as ex:
                            db.rollback()
                            st.error(f"Failed to update status: {ex}")

                st.markdown("<hr style='border:0; border-top:1px solid #E5E5E5; margin: 1.5rem 0;'>", unsafe_allow_html=True)

    # ── TAB 6: CONSOLE SETTINGS ───────────────────────────────────────────────
    with tab_settings:
        st.markdown("<h3>Console Settings</h3>", unsafe_allow_html=True)
        st.markdown(
            "<p style='color:#6B6B6B; font-size:14px; margin-bottom: 1.5rem;'>"
            "Change your Super Admin account email and/or update your login password."
            "</p>",
            unsafe_allow_html=True,
        )

        st.markdown("<div class='uqms-card'>", unsafe_allow_html=True)
        st.write("#### Account Credentials")

        with st.form("super_admin_settings_form"):
            new_email = st.text_input(
                "Super Admin Email",
                value=current_user.email,
                placeholder="superadmin@uqms.edu"
            )
            current_pass = st.text_input(
                "Current Password (required to save changes)",
                type="password",
                placeholder="••••••••"
            )
            new_pass = st.text_input(
                "New Password (optional)",
                type="password",
                placeholder="Min 8 characters, at least 1 number"
            )
            new_pass_confirm = st.text_input(
                "Confirm New Password (optional)",
                type="password",
                placeholder="••••••••"
            )
            submit_creds = st.form_submit_button("Update Credentials", use_container_width=True)

        if submit_creds:
            errors = []
            if not new_email.strip():
                errors.append("Email address is required.")
            if not current_pass:
                errors.append("Current password is required to save changes.")
            if new_pass:
                if len(new_pass) < 8:
                    errors.append("New password must be at least 8 characters.")
                elif not any(ch.isdigit() for ch in new_pass):
                    errors.append("New password must contain at least one number.")
                if new_pass != new_pass_confirm:
                    errors.append("New passwords do not match.")

            if errors:
                for e in errors:
                    st.error(f"{e}")
            else:
                from services.auth_service import AuthService
                auth_svc = AuthService(db)
                try:
                    updated_user = auth_svc.update_user_credentials(
                        user_id=current_user.id,
                        current_password=current_pass,
                        new_email=new_email,
                        new_password=new_pass if new_pass else None
                    )
                    st.session_state.user = updated_user
                    st.success("Super Admin credentials updated successfully!")
                    st.rerun()
                except ValueError as ve:
                    st.error(f"{ve}")
                except Exception as ex:
                    st.error(f"Error updating credentials: {ex}")
        st.markdown("</div>", unsafe_allow_html=True)

    # ── TAB 6: AUDIT LOG ───────────────────────────────────────────────────────
    with tab_audit:
        st.markdown("<h3>Platform Audit Log</h3>", unsafe_allow_html=True)
        st.markdown(
            "<p style='color:#6B6B6B; font-size:14px; margin-bottom: 1.5rem;'>"
            "Cross-tenant activity log showing all significant platform actions."
            "</p>",
            unsafe_allow_html=True,
        )

        audit_entries = (
            db.query(AuditLog)
            .order_by(AuditLog.created_at.desc())
            .limit(200)
            .all()
        )

        if not audit_entries:
            st.info("No audit events recorded yet.")
        else:
            audit_data = []
            for entry in audit_entries:
                uni_name = entry.university.name if entry.university else "— (System)"
                actor_name = entry.actor.name if entry.actor else "—"
                audit_data.append({
                    "Timestamp": to_ist(entry.created_at).strftime("%Y-%m-%d %H:%M:%S") if entry.created_at else "—",
                    "University": uni_name,
                    "Actor": actor_name,
                    "Action": entry.action,
                    "Target": f"{entry.target_type or ''}#{entry.target_id or ''}",
                    "Details": entry.details or "",
                })

            st.dataframe(
                pd.DataFrame(audit_data),
                use_container_width=True,
                hide_index=True,
            )
