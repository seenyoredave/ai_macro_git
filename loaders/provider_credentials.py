"""Read credentials without printing values or authenticated URLs."""
import os


def provider_key(name):
    value = str(os.getenv(name, '') or '').strip()
    if value:
        return value
    try:
        import streamlit as st
        return str(st.secrets.get(name, '') or '').strip()
    except Exception:
        return ''


def require_provider_key(name):
    value = provider_key(name)
    if not value:
        raise RuntimeError(f'{name} is not configured')
    return value
