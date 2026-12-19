from __future__ import annotations

import zipfile
from pathlib import Path

from docx import Document
from openpyxl import Workbook
from PIL import Image
from pptx import Presentation

from agent_group.config import AppSettings
from agent_group.files import FilePipeline, decode_text_smart, detect_local_paths_in_text, smart_slice_text


def test_gbk_utf16_and_large_slice(tmp_path: Path):
    settings = AppSettings(data_dir=tmp_path / "data", max_extract_chars=600)
    pipe = FilePipeline(settings)

    gbk_bytes = "你好，跨 Harness 群聊！这是 GBK 中文文件。\n第二行内容。".encode("gbk")
    att_gbk = pipe.ingest_upload("g1", "notes_gbk.txt", gbk_bytes)
    assert "跨 Harness 群聊" in att_gbk.extracted_text
    assert att_gbk.parse_status == "ok"

    u16_bytes = "UTF16 中文测试\nOK!".encode("utf-16")
    text, enc = decode_text_smart(u16_bytes)
    assert "UTF16 中文测试" in text
    assert enc == "utf-16"

    big = "\n".join(f"line-{i:04d} payload data" for i in range(400))
    sliced, trunc, total = smart_slice_text(big, 800, add_line_numbers=True)
    assert trunc is True
    assert total == 400
    assert "line-0000" in sliced and "line-0399" in sliced


def test_csv_docx_xlsx_pptx_image_zip_binary(tmp_path: Path):
    settings = AppSettings(data_dir=tmp_path / "data")
    pipe = FilePipeline(settings)

    # CSV
    csv_att = pipe.ingest_upload("g1", "data.csv", "名称,数量\n大肥鱼,3\n白龙娘,1\n".encode("gbk"))
    assert "| 名称 | 数量 |" in csv_att.extracted_text
    assert "大肥鱼" in csv_att.extracted_text

    # DOCX
    docx_p = tmp_path / "sample.docx"
    doc = Document()
    doc.add_heading("架构评审", level=1)
    doc.add_paragraph("这是正文段落。")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "模块"
    tbl.cell(0, 1).text = "负责人"
    tbl.cell(1, 0).text = "Bus"
    tbl.cell(1, 1).text = "agy"
    doc.save(docx_p)
    docx_att = pipe.ingest_local_ref("g1", str(docx_p))
    assert "架构评审" in docx_att.extracted_text
    assert "| 模块 | 负责人 |" in docx_att.extracted_text

    # XLSX
    xlsx_p = tmp_path / "sheet.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "模型清单"
    ws.append(["Harness", "Model"])
    ws.append(["codex", "gpt-6.3-astra"])
    wb.save(xlsx_p)
    xlsx_att = pipe.ingest_local_ref("g1", str(xlsx_p))
    assert "模型清单" in xlsx_att.extracted_text
    assert "gpt-6.3-astra" in xlsx_att.extracted_text

    # PPTX
    pptx_p = tmp_path / "deck.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    slide.shapes.title.text = "Agent Group Deck"
    slide.notes_slide.notes_text_frame.text = "演示备注"
    prs.save(pptx_p)
    pptx_att = pipe.ingest_local_ref("g1", str(pptx_p))
    assert "Agent Group Deck" in pptx_att.extracted_text
    assert "演示备注" in pptx_att.extracted_text

    # PNG Image + thumbnail
    img_p = tmp_path / "pic.png"
    Image.new("RGB", (640, 480), (0, 153, 255)).save(img_p)
    img_att = pipe.ingest_local_ref("g1", str(img_p))
    assert img_att.extracted_meta["width"] == 640
    assert img_att.thumb_path and Path(img_att.thumb_path).exists()

    # ZIP with README
    zip_p = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zip_p, "w") as zf:
        zf.writestr("README.md", "# Hello Zip\nInside archive.")
        zf.writestr("bin/app.dat", b"\x00\x01\x02\x03")
    zip_att = pipe.ingest_local_ref("g1", str(zip_p))
    assert "README.md" in zip_att.extracted_text
    assert "Hello Zip" in zip_att.extracted_text

    # Unknown binary
    bin_att = pipe.ingest_upload("g1", "blob.bin", b"\x00\xff\x10\x20\x00\x00")
    assert bin_att.parse_status == "metadata_only"

    # Local path auto-detection
    detected = detect_local_paths_in_text(f'请看这个文件 "{docx_p}" 和 file:{xlsx_p}')
    assert str(docx_p.resolve()) in detected
    assert str(xlsx_p.resolve()) in detected
