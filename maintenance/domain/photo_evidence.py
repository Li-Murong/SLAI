"""Public text observations extracted from a work-order photo."""


def photo_description(analysis):
    if analysis.get("status") != "ANALYZED":
        return ""
    return (
        analysis.get("description")
        or "；".join(analysis.get("observations", []))
        or "从这张照片暂时看不出可以确认的异常。"
    )


def photo_context(photo):
    analysis = photo["analysis"]
    description = photo_description(analysis)
    if not description:
        return None
    usable = analysis.get("image_quality") != "UNUSABLE"
    return {
        "attachment_id": photo["attachment_id"],
        "description": description,
        "image_quality": analysis.get("image_quality"),
        "device_type": analysis.get("device_type") if usable else None,
        "visible_damage": bool(usable and analysis.get("visible_damage")),
        "visible_symptom": analysis.get("visible_symptom") if usable else None,
        "observations": analysis.get("observations", []) if usable else [],
        "limitations": analysis.get("limitations"),
        "suggested_questions": analysis.get("suggested_questions", []) if usable else [],
    }
