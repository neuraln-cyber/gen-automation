"""Compatibility contract for the reviewed Anima base + face detailer graph."""

# Specialize only the FaceDetailer step binding in this immutable template.
ANIMA_DETAILER_STEPS_SHA256 = "cc3af1aa5c45e275f62de86b24aee1f65218ddee5f6f72eaebb925eb23fec467"

ANIMA_STYLE_WORKFLOWS = frozenset(
    {
        ANIMA_DETAILER_STEPS_SHA256,
        "97a102f72e7ff26d64710262203421c034336759e450ad30e848701d96a6709e",
    }
)
