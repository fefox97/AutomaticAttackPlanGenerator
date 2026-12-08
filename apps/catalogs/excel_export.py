"""Read-only Excel export for the Asset Types catalogue."""

from io import BytesIO

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell


ASSET_TYPE_COLUMNS = (
    ('ID', 'AssetTypeID'),
    ('Name', 'Name'),
    ('Description', 'Description'),
    ('Primary Label', 'PrimaryLabel'),
    ('Secondary Label', 'SecondaryLabel'),
    ('Color', 'Color'),
    ('Ports', 'Ports'),
)


def asset_types_workbook(rows):
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet('AssetTypes')
    sheet.append([header for header, _ in ASSET_TYPE_COLUMNS])
    for row in rows:
        cells = []
        for _, attribute in ASSET_TYPE_COLUMNS:
            value = getattr(row, attribute)
            if isinstance(value, str):
                cell = WriteOnlyCell(sheet, value=value)
                # Catalogue text is data, never an Excel formula or error value.
                cell.data_type = 's'
                cells.append(cell)
            else:
                cells.append(value)
        sheet.append(cells)
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output
