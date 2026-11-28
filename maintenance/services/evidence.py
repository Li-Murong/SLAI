import base64
import binascii
import warnings
from io import BytesIO

from PIL import Image, UnidentifiedImageError

MAX_IMAGE_BYTES = 3 * 1024 * 1024


def decode_image(encoded):
    if not isinstance(encoded, str) or len(encoded) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
        raise ValueError("仅支持不超过 3 MiB 的 PNG 或 JPEG")
    try:
        data = base64.b64decode(encoded, validate=True)
        if not 0 < len(data) <= MAX_IMAGE_BYTES:
            raise ValueError("图片大小无效")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=["JPEG", "PNG"]) as img:
                format = img.format
                if img.width * img.height > 16000000 or getattr(img, "n_frames", 1) > 1:
                    raise ValueError("图片尺寸过大或包含动画")
                img.verify()
            with Image.open(BytesIO(data), formats=[format]) as img:
                img.load()
            return data, "image/jpeg" if format == "JPEG" else "image/png"
    except (
        OSError,
        SyntaxError,
        binascii.Error,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        raise ValueError("图片不是完整有效的 PNG 或 JPEG") from None
