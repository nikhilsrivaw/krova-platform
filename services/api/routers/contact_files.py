"""
Uploading a contact list for a campaign - CSV, Excel or a sheet's text - read by shared/campaigns/contact_file.py.

Nothing is saved here: the page gets back the phone column it found (and every other one it could be), each person's
values by column, and the lines it skipped with why. The page turns that into the rows a call, WhatsApp or feedback
campaign sends - so a list is checked by the owner before anyone is called or messaged.
"""

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile, status
from pydantic import BaseModel

from services.api.dependencies import OwnerOrAdminDep
from shared.campaigns import contact_file

router = APIRouter(prefix="/contact-files", tags=["contact-files"])


class ContactRowOut(BaseModel):
    phone: str
    values: dict[str, str]


class ContactFileOut(BaseModel):
    columns: list[str]
    phone_column: str
    phone_columns: list[str]
    name_column: str | None
    rows: list[ContactRowOut]
    skipped: list[dict]
    total_lines: int


@router.post("/parse", response_model=ContactFileOut)
async def parse(
    current_user: OwnerOrAdminDep,
    file: UploadFile = File(...),
    phone_column: str | None = Form(default=None),
) -> ContactFileOut:
    content = await file.read(contact_file.MAX_FILE_BYTES + 1)
    try:
        parsed = contact_file.parse_file(file.filename or "", content, phone_column=phone_column)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return ContactFileOut(
        columns=parsed.columns, phone_column=parsed.phone_column, phone_columns=parsed.phone_columns,
        name_column=parsed.name_column,
        rows=[ContactRowOut(phone=r.phone, values=r.values) for r in parsed.rows],
        skipped=parsed.skipped, total_lines=parsed.total_lines,
    )


@router.get("/sample")
async def sample(current_user: OwnerOrAdminDep) -> Response:
    return Response(
        content=contact_file.SAMPLE_CSV, media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="contact-list-sample.csv"'},
    )
