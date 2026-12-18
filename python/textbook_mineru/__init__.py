"""textbook-mineru 公共 Python 模块（按需懒加载，保持 ``python -m`` 无告警）。"""

__all__ = [
    "OMML_STRUCTURES",
    "HARD_OMML_KEYS",
    "audit_docx_omml_and_glyphs",
    "audit_docx_with_legacy",
    "archive_unreferenced_figs",
    "state_tracker",
    "toc_probe",
]


def __getattr__(name):
    if name == "archive_unreferenced_figs":
        from .fig_audit import archive_unreferenced_figs
        return archive_unreferenced_figs
    if name == "state_tracker":
        from importlib import import_module

        return import_module(".state_tracker", __name__)
    if name == "toc_probe":
        from importlib import import_module

        return import_module(".toc_probe", __name__)
    if name in __all__:
        from . import docx_audit
        return getattr(docx_audit, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
