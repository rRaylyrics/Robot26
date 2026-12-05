"""Platform-owned language policy for human-readable task output."""

DEFAULT_OUTPUT_LOCALE = "zh-CN"
SUPPORTED_OUTPUT_LOCALES = (DEFAULT_OUTPUT_LOCALE, "en-US")
# Keep the language names available when rendering previously recorded runs.
OUTPUT_LANGUAGES = {
    "zh-CN": "Simplified Chinese",
    "en-US": "English",
    "ja-JP": "Japanese",
    "de-DE": "German",
    "fr-FR": "French",
    "ar": "Arabic",
    "ko-KR": "Korean",
    "es-ES": "Spanish",
    "pt-BR": "Brazilian Portuguese",
    "ru-RU": "Russian",
    "it-IT": "Italian",
}


def output_language_instruction(locale, prose):
    if not isinstance(locale, str) or locale not in OUTPUT_LANGUAGES:
        locale = DEFAULT_OUTPUT_LOCALE
    language = OUTPUT_LANGUAGES[locale]
    return (
        f"Output language: {language} ({locale}). Write {prose} in {language}, "
        "even when the task instruction, reference images, rules or previous memory "
        "use another language. Describe evidence sources in the requested language. "
        "Keep the required response format, JSON keys, enum values, identifiers and "
        "any fields that explicitly require a verbatim copy exactly as specified."
    )


def validate_output_locale(value):
    if value not in SUPPORTED_OUTPUT_LOCALES:
        raise ValueError("output_locale 必须是 " + " / ".join(SUPPORTED_OUTPUT_LOCALES))
    return value


def fixed_output_locale(locale):
    """Use English for fixed report copy until a locale has dedicated templates."""
    if not isinstance(locale, str) or locale not in OUTPUT_LANGUAGES:
        return DEFAULT_OUTPUT_LOCALE
    return locale if locale in ("zh-CN", "en-US", "ja-JP") else "en-US"
