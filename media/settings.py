DEFAULT_FX = {
    "blur_face": False, "blur_private": False, "blur_body": False,
    "cover_mode": "off",                 # off | inpaint | blur | crop
    "cover_region": [70, 88, 30, 12],    # x, y, w, h in percent of the frame
    "wm_on": False, "wm_text": "", "wm_image": False,
    "wm_color": "#FFFFFF", "wm_opacity": 90, "wm_size": 30,   # size = % of media width
}
BLUR_KEYS = ("blur_face", "blur_private", "blur_body")


def fx_of(options: dict) -> dict:
    return {**DEFAULT_FX, **(options or {}).get("fx", {})}


def blur_on(fx: dict) -> bool:
    return any(fx[k] for k in BLUR_KEYS)


def active(fx: dict) -> bool:
    return blur_on(fx) or fx["cover_mode"] != "off" or bool(fx["wm_on"] and (fx["wm_text"] or fx["wm_image"]))
