# app/pages/rag_chat_page.py
"""
Student-facing RAG chat interface.
Scoped automatically to the logged-in university_id and isolated per student.
"""

import streamlit as st
from models.university import University
from models.user import UserRole
from services.rag_chat import answer_query
from services.billing import is_subscription_active, sync_expired_status


def render(uni, user) -> None:
    db = st.session_state.get("db")
    if db is not None and uni is not None:
        fresh_uni = db.query(University).filter(University.id == uni.id).first()
        if fresh_uni:
            uni = fresh_uni
            st.session_state.university = fresh_uni
        sync_expired_status(db, uni)

    st.markdown("<h2>RAG Chat</h2>", unsafe_allow_html=True)
    admin_hint = ""
    if getattr(user, "role", None) in (UserRole.admin, UserRole.super_admin, "admin", "super_admin"):
        admin_hint = "<br><i>For operational data (tickets, students, feedback), use the <b>Admin Assistant</b> page.</i>"
    st.markdown(
        f"<p style='color:#6B6B6B; font-size:14px; margin-bottom: 1.5rem;'>"
        f"Ask questions answered from <b>{uni.name}</b>'s uploaded knowledge base — "
        f"FAQs, policies, circulars, and documents. "
        f"Queries outside the knowledge base are automatically escalated to a support ticket."
        f"{admin_hint}"
        f"</p>",
        unsafe_allow_html=True,
    )

    if not is_subscription_active(uni):
        is_admin = getattr(user, "role", None) in (UserRole.admin, UserRole.super_admin, "admin", "super_admin")
        sub_msg = (
            "Your institution's trial or subscription has ended. Go to <b>Admin Dashboard &rarr; Billing &amp; Plan</b> to recharge and restore AI queries."
            if is_admin
            else "Please contact your institution's admissions or support office for assistance. You can still submit tickets under <b>Student Dashboard</b>."
        )
        st.markdown(
            f"""
            <div class='uqms-card' style='padding: 2.5rem 1.5rem; text-align: center; border: 1px solid #E4E4E7; background: #FAFAFA; border-radius: 8px; margin-top: 1rem;'>
                <p style='color: #52525B; font-size: 15px; margin: 0; font-weight: 500;'>
                    The 24/7 AI query service for <b>{uni.name}</b> is temporarily paused pending subscription renewal.
                </p>
                <p style='color: #71717A; font-size: 13px; margin: 8px 0 0 0;'>
                    {sub_msg}
                </p>
            </div>
            """,
            unsafe_allow_html=True,
        )
        return

    # Init chat history in session state - scoped to university AND user to prevent leaks
    history_key = f"chat_history_{uni.id}_{user.id}"
    if history_key not in st.session_state:
        st.session_state[history_key] = []

    history = st.session_state[history_key]

    # Render previous messages
    for msg in history:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if msg["role"] == "assistant" and msg.get("escalate"):
                st.warning("This query has been flagged for escalation to a support ticket.")

    # Input box
    query = st.chat_input("Type your question here…", key=f"chat_input_{uni.id}_{user.id}")

    if query:
        # Check rate limiter
        from services.rate_limiter import rag_query_limiter
        allowed, retry_after = rag_query_limiter.record_attempt(user.email)
        if not allowed:
            st.error(f"Too many requests. Please wait {retry_after} second{'s' if retry_after != 1 else ''} before trying again.")
        else:
            # Show user message
            with st.chat_message("user"):
                st.markdown(query)
            history.append({"role": "user", "content": query})

            # Get answer
            with st.chat_message("assistant"):
                with st.spinner("Searching knowledge base…"):
                    result = answer_query(uni.id, query, db=st.session_state.db, student_id=user.id, chat_history=history)

                answer_text = result["answer"]

                st.markdown(answer_text)

                col1, col2 = st.columns([3, 1])
                with col2:
                    st.markdown(
                        f"<p style='font-size:12px; color:#6B6B6B; text-align:right; margin:0;'>"
                        f"{result['chunks_used']} chunk(s) used"
                        f"</p>",
                        unsafe_allow_html=True
                    )

                if result["escalate"]:
                    st.warning("Flagged for escalation to a support ticket.")

            history.append({
                "role": "assistant",
                "content": answer_text,
                "escalate": result["escalate"],
            })

            # Log student query for admin visibility (student role only, not admin)
            try:
                from models.user import UserRole
                if user.role == UserRole.student:
                    from services.rag_chat import classify_query_category
                    from models.student_query_log import StudentQueryLog
                    category = classify_query_category(query)
                    log_entry = StudentQueryLog(
                        university_id=uni.id,
                        student_id=user.id,
                        query_text=query,
                        category=category,
                    )
                    st.session_state.db.add(log_entry)
                    st.session_state.db.commit()
            except Exception:
                st.session_state.db.rollback()  # Recover session so future queries aren't poisoned
                pass  # Never break chat for a logging failure

    # Clear chat button
    if history:
        st.markdown("<div style='margin-top:1.5rem;'>", unsafe_allow_html=True)
        if st.button("Clear chat", key=f"clear_chat_{uni.id}_{user.id}", use_container_width=True):
            st.session_state[history_key] = []
            st.rerun()
        st.markdown("</div>", unsafe_allow_html=True)
