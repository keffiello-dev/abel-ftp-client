import tempfile
from pathlib import Path
from PySide6.QtGui import QImageReader
from .transfers import Cancelled

def download_preview(adapter,path,cancel,byte_limit=20*1024*1024,pixel_limit=50_000_000):
    if Path(path).suffix.lower() not in ('.jpg','.jpeg','.png','.webp','.bmp'):raise ValueError('Voorbeeld ondersteunt JPEG, PNG, WebP en BMP.')
    with tempfile.TemporaryDirectory(prefix='abel-preview-') as directory:
        target=Path(directory)/('image'+Path(path).suffix);count=0
        with target.open('wb') as output:
            class Bounded:
                def write(self,data):
                    nonlocal count
                    if cancel.is_set():raise Cancelled()
                    count+=len(data)
                    if count>byte_limit:raise ValueError('Afbeelding overschrijdt de limiet van 20 MB.')
                    return output.write(data)
            adapter.read_from(path,Bounded(),0,lambda n:None)
        reader=QImageReader(str(target));size=reader.size()
        if not size.isValid() or size.width()*size.height()>pixel_limit:raise ValueError('Afbeelding is ongeldig of groter dan 50 megapixels.')
        image=reader.read()
        if image.isNull():raise ValueError('Deze afbeelding kan niet worden geopend.')
        if cancel.is_set():raise Cancelled()
        return image


from dataclasses import dataclass
@dataclass(frozen=True)
class TextPreview:
    text:str
    encoding:str
    truncated:bool

class PreviewLimitReached(Exception):pass

def download_text_preview(adapter,path,cancel,byte_limit=2097152):
    if not 1<=byte_limit<=2097152:raise ValueError('Ongeldige tekstlimiet.')
    data=bytearray();truncated=False
    class Bounded:
        def write(self,value):
            nonlocal truncated
            if cancel.is_set():raise Cancelled()
            available=byte_limit-len(data);data.extend(value[:available])
            if len(value)>available:truncated=True;raise PreviewLimitReached()
            return len(value)
    try:
        if hasattr(adapter,'read_bounded'):truncated=adapter.read_bounded(path,Bounded(),byte_limit,lambda n:None)
        else:adapter.read_from(path,Bounded(),0,lambda n:None)
    except PreviewLimitReached:pass
    raw=bytes(data)
    if raw.startswith(b'\xff\xfe') or raw.startswith(b'\xfe\xff'):
        encoding='UTF-16';text=raw.decode('utf-16',errors='replace')
    elif raw.startswith(b'\xef\xbb\xbf'):
        encoding='UTF-8 BOM';text=raw.decode('utf-8-sig',errors='replace')
    else:
        try:encoding='UTF-8';text=raw.decode('utf-8')
        except UnicodeDecodeError:encoding='Windows-1252';text=raw.decode('cp1252',errors='replace')
    if cancel.is_set():raise Cancelled()
    return TextPreview(text,encoding,truncated)
