"""Self-contained fixtures extracted from the upstream semantic test suites.

Only synthetic records and image generation are needed by the client tests;
the private Shots server and SVN publication implementation are not required.
"""
import io
import uuid
from PIL import Image

LID = "3eafaf71-b149-4afb-b726-b1640ea1b25c"
FID = "e1e90f8e-d3d7-4656-a0b0-c9b62d3e529f"
RID = "51fe38a5-4573-4e73-8c58-4640fce08a25"
MD = "regions/" + FID + ".md"


def snapshot(revision=2):
    return {"layer": {"schema_version": 1, "layer_uuid": LID, "name": "乙区", "category": "场景设计",
            "map_key": "WLarge_N", "space_no": "501", "coordinate_system": "unreal_cm",
            "future_field": {"preserve": True},
            "features": [{"uuid": FID, "name": "城门", "geometry": {"type": "polygon", "points": [[0, 0, 0], [100, 0, 0], [0, 100, 0]]}, "description_path": MD}]},
            "documents": {MD: "# 城门\n\n人可以阅读的设计文档。"},
            "source": {"repository_uuid": RID, "repository_root": "https://svn.example.test/design",
                       "layer_path": "SemanticLayers/场景设计/乙区", "revision": revision, "author": "alice", "date": "2026-09-16T00:00:00Z"}}


def ring(x0, y0, x1, y1, z=0):
    return [[x0, y0, z], [x1, y0, z], [x1, y1, z], [x0, y1, z]]


def shape(kind, points, **fields):
    return {"uuid": str(uuid.uuid4()), "type": kind, "points": points, **fields}


def compound(revision=2):
    body = snapshot(revision)
    body["layer"].update(schema_version=2, description_path="document.md")
    feature = body["layer"]["features"][0]
    feature.pop("geometry")
    feature["display_color"] = "#3aB2C4"
    feature["geometries"] = [
        shape("polygon", ring(0, 0, 100, 100), holes=[ring(30, 30, 70, 70)], z_range=[0, 10]),
        shape("point", [[10, 10, 5]]),
        shape("path", [[150, 10, 0], [150, 20, 0]], unbounded_z=True),
        shape("sublevels", ring(200, 200, 210, 210) + ring(300, 300, 310, 310), sublevels=["A", "B"])]
    body["documents"]["document.md"] = "# 文件总体设计\n\n文件文档，与每个逻辑语义的说明独立。"
    return body


def png(color="red"):
    buffer = io.BytesIO()
    Image.new("RGB", (3, 2), color).save(buffer, format="PNG")
    return buffer.getvalue()
