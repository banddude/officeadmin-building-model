"""Shared company-profile sheet frame, bounded content, and local PDF delivery.

Presentation inputs only: no canonical geometry, approval or survey evidence is
created. Coordinates are paper millimetres, top-left origin, positive Y down.
"""
from __future__ import annotations
import argparse
import base64
from dataclasses import dataclass
import hashlib
import io
import json
import math
from functools import lru_cache
import subprocess
import unicodedata
import os
from pathlib import Path
import re

_WORD_WRAP_TOKEN_RE = re.compile(r' *[^ ]+| +$')
_FONT_SUBSET_PREFIX_RE = re.compile(r'^[A-Z]{6}\+')
_ASSET_PNG_PATH_RE = re.compile(r'assets/[0-9a-f]{64}\.png')
_SHA256_HEX_RE = re.compile(r'[0-9a-f]{64}')
from types import MappingProxyType
from typing import Mapping
import xml.etree.ElementTree as ET

from .blank_set import _decode, _json, _sha, _identifier, _date, _runtime, BlankSheetSetError
from .sheet_pdf import _dependencies

SVG = 'http://www.w3.org/2000/svg'
XML_SPACE = '{http://www.w3.org/XML/1998/namespace}space'
ET.register_namespace('', SVG)
FIELDS = {'company','license','phone','email','company_address','company_city','project','client',
          'address','city','project_number','drawn_by','checked_by','scale','issue','revision_description'}
DEFAULT_TEMPLATE = {'width_mm':914.4,'height_mm':609.6,'margin_mm':7.055555556,
                    'rail_width_mm':87.136111111,'rail_inset_mm':6.35}


_NON_PRINTING_CATEGORIES = frozenset(('Cc','Cf','Cs','Cn','Zl','Zp'))
_SUPPORTED_FONT_FAMILIES = frozenset(('Liberation Sans','DejaVu Sans','sans-serif'))
_SUPPORTED_FONT_WEIGHTS = frozenset((300,400,500,600,700))
_HEX_COLOR_RE = re.compile(r'none|#[0-9a-fA-F]{6}')
_POINTS_SPLIT_RE = re.compile(r'[\s,]+')
_ROTATE_TRANSFORM_RE = re.compile(r'rotate\((-?90|-?270|180)(?:\.0+)? (-?[0-9.]+) (-?[0-9.]+)\)')
_XML_SPACE_VALUES = frozenset(('preserve','default'))
_ANCHOR_OFFSETS = {'start': 0, 'middle': .5, 'end': 1}
_ALLOWED_BODY_ATTRS = {
    'g': frozenset((XML_SPACE,)),
    'rect': frozenset(('x','y','width','height','fill','stroke','stroke-width')),
    'line': frozenset(('x1','y1','x2','y2','stroke','stroke-width')),
    'circle': frozenset(('cx','cy','r','fill','stroke','stroke-width')),
    'polyline': frozenset(('points','fill','stroke','stroke-width','stroke-linejoin')),
    'polygon': frozenset(('points','fill','stroke','stroke-width','stroke-linejoin')),
    'text': frozenset(('x','y','font-size','font-family','font-weight','text-anchor','fill',XML_SPACE,'transform')),
}


def _xml_strings(value):
    """Reject XML 1.0 invalid code points before any output is reserved."""
    if isinstance(value,str):
        if value.isascii() and value.isprintable():
            return
        if any(not (ord(c) in (9,10,13) or 0x20<=ord(c)<=0xD7FF or
                    0xE000<=ord(c)<=0xFFFD or 0x10000<=ord(c)<=0x10FFFF) for c in value):
            raise ValueError('input contains an XML-invalid character')
    elif isinstance(value,dict):
        for key,item in value.items():_xml_strings(key);_xml_strings(item)
    elif isinstance(value,(list,tuple)):
        for item in value:_xml_strings(item)


def _printable(text):
    if not isinstance(text,str):raise ValueError('sheet text must be a string')
    if text.isascii() and text.isprintable():
        return text
    _xml_strings(text)
    for index,char in enumerate(text):
        if unicodedata.category(char) in _NON_PRINTING_CATEGORIES:
            raise ValueError(f'sheet text contains non-printing/control character U+{ord(char):04X} at character {index}')
    return text


@lru_cache(maxsize=16)
def _font(family='Liberation Sans',weight=400):
    """Resolve a real installed face and use its actual FreeType advances.

    The resolved family is written into SVG, rather than measuring one font
    and asking Cairo/browser fallback to choose another. Fontconfig and the
    selected font file are explicit local runtime requirements.
    """
    from PIL import ImageFont
    try:
        from fontTools.ttLib import TTFont, TTLibError
    except ImportError as exc:
        raise ValueError(f'sheet font {family}: fontTools is required; install the declared project dependencies') from exc
    actual=family
    try:
        query=family+(':style=Bold' if weight>=600 else ':style=Regular')
        result=subprocess.run(['fc-match','-f','%{file}\n%{family}\n%{postscriptname}\n%{index}\n',query],
                              check=True,capture_output=True,text=True).stdout.splitlines()
        path,actual,postscript=result[0],result[1].split(',')[0],result[2].split(',')[0]
        index=int(result[3])
        if index<0 or index>65535:raise ValueError('named variable-font instances are unsupported')
        raw=Path(path).read_bytes()
        if raw[:4] not in {b'\x00\x01\x00\x00',b'OTTO',b'ttcf',b'true'}:
            kind={b'wOF2':'WOFF2',b'wOFF':'WOFF'}.get(raw[:4],'unknown')
            raise ValueError(f'resolved font {actual} requested as {family} uses unsupported {kind} format; '
                             'select/install a readable TrueType/OpenType face; webfont decoding is not supported')
        font=ImageFont.truetype(io.BytesIO(raw),1000,index=index)
        with TTFont(io.BytesIO(raw),fontNumber=index,lazy=True) as face:
            cmap=face.getBestCmap() or {}
            codepoints=frozenset(cp for cp,glyph in cmap.items() if face.getGlyphID(glyph)!=0)
            font._oabm_codepoints=codepoints
            font._oabm_ascii_printable_ok=all(cp in codepoints for cp in range(0x20,0x7F))
        font._oabm_font_sha256=_sha(raw)
    except (OSError,subprocess.SubprocessError,IndexError,ValueError,TTLibError,ImportError) as exc:
        raise ValueError(f'sheet font {family} (resolved {actual}): {exc}; requires Fontconfig (fc-match), '
                         'fontTools and a readable supported TrueType/OpenType face') from exc
    return font,actual,path,postscript


@lru_cache(maxsize=8192)
def _font_metrics_1000(font_family: str, font_weight: int, text: str) -> tuple[float, tuple[int, int, int, int]]:
    font,_,_,_=_font(font_family,font_weight)
    return font.getlength(text), font.getbbox(text,anchor='ls')


def validate_sheet_text(text: str, *, font_family: str | None = None,
                        font_weight: int = 400) -> str:
    """Validate printable XML text; optionally require every glyph in one face.

    Omit the family for source validation before layout chooses a font. Every
    actual measurement/render path supplies the selected face and checks cmap
    coverage; no fallback, normalization or replacement glyph is inferred.
    """
    _printable(text)
    if font_family is not None:
        if font_family not in _SUPPORTED_FONT_FAMILIES or font_weight not in _SUPPORTED_FONT_WEIGHTS:
            raise ValueError('unsupported sheet font family/weight')
        font,actual,_,postscript=_font(font_family,font_weight)
        if text.isascii() and font._oabm_ascii_printable_ok:
            return text
        codepoints=font._oabm_codepoints
        for index,char in enumerate(text):
            if ord(char) not in codepoints:
                raise ValueError(f'sheet text glyph U+{ord(char):04X} {char!r} at character {index} is unavailable '
                    f'in resolved font {actual} ({postscript}), requested {font_family}; '
                    'choose a font containing that glyph or supply an explicit supported value')
    return text


def measure_sheet_text(text: str, font_size_mm: float, *,
                       font_family: str = 'Liberation Sans', font_weight: int = 400) -> float:
    """Return occupied width in mm, including ink bearings and 1% margin.

    This is the shared wrapping/capacity helper. It measures the installed face
    selected by Fontconfig with Pillow/FreeType. Printable XML-valid Unicode
    must have complete coverage in the selected face; missing glyphs fail explicitly.
    Final sheet composition remains responsible for position/bounds validation.
    """
    validate_sheet_text(text,font_family=font_family,font_weight=font_weight)
    if type(font_size_mm) not in (int,float) or not math.isfinite(font_size_mm) or font_size_mm<=0:
        raise ValueError('font size must be positive finite millimetres')
    if font_family not in _SUPPORTED_FONT_FAMILIES or font_weight not in _SUPPORTED_FONT_WEIGHTS:
        raise ValueError('unsupported sheet font family/weight')
    length,ink=_font_metrics_1000(font_family,font_weight,text)
    return (max(length,ink[2])-min(0,ink[0]))*font_size_mm/1000*1.01


def _advance(text,size,weight=400,family='Liberation Sans'):
    return measure_sheet_text(text,size,font_weight=weight,font_family=family)


def _object(value, allowed, label, required=()):
    if not isinstance(value, dict) or set(value)-set(allowed) or not set(required)<=set(value):
        raise ValueError(f'{label}: expected fields {sorted(allowed)}; required {sorted(required)}')
    return value


def _fields(value, label):
    _object(value, FIELDS, label)
    for key, text in value.items():
        if not isinstance(text,str) or any(ord(c)<32 for c in text):
            raise ValueError(f'{label}.{key}: supply a single-line string (empty explicitly clears it)')
        _printable(text)
    return dict(value)


def _template(value):
    _object(value, DEFAULT_TEMPLATE, 'template')
    result={**DEFAULT_TEMPLATE,**value}
    for key, number in result.items():
        if type(number) not in (int,float) or not math.isfinite(number) or number<=0:
            raise ValueError(f'template.{key}: positive finite millimetres required')
    w,h,m,r,i=(result[k] for k in DEFAULT_TEMPLATE)
    if w-2*m-r<=0 or h-2*m<=0 or r-2*i<=0:
        raise ValueError('template: margin/rail/inset leave no usable drawing or rail area')
    return result


@dataclass(frozen=True)
class ResolvedCompanySheet:
    id: str
    title: str
    width_mm: float
    height_mm: float
    drawing_bounds_mm: tuple[float,float,float,float]
    fields: Mapping[str,str]
    template: Mapping[str,float]
    # Detached, immutable asset bytes; rendering never rereads mutable paths.
    logos: tuple[tuple[str,bytes], ...] = ()


@dataclass(frozen=True)
class SheetImageAsset:
    """Explicit local PNG presentation asset; never accepted through body SVG."""
    id: str
    png_bytes: bytes
    bounds_mm: tuple[float,float,float,float]
    attribution: str
    provenance: Mapping[str,str]


def _sheet_images(images, bounds):
    from PIL import Image
    images=tuple(images)
    if len(images)>8:raise ValueError('at most eight sheet images supported')
    result=[];seen=set()
    for asset in images:
        if not isinstance(asset,SheetImageAsset):raise ValueError('typed SheetImageAsset required')
        _identifier(asset.id,'image id')
        if asset.id in seen:raise ValueError('duplicate sheet image id')
        seen.add(asset.id)
        if not isinstance(asset.png_bytes,bytes) or len(asset.png_bytes)>8*1024*1024:raise ValueError('bounded immutable PNG bytes required')
        try:
            with Image.open(io.BytesIO(asset.png_bytes)) as image:
                if image.format!='PNG' or image.width*image.height>16_000_000:raise ValueError('bounded PNG required')
                image.verify()
            # CRC/header verification alone accepts invalid compressed IDAT data.
            with Image.open(io.BytesIO(asset.png_bytes)) as image:
                image.load()
        except (OSError,ValueError,SyntaxError) as exc:raise ValueError('invalid sheet image PNG') from exc
        box=tuple(asset.bounds_mm)
        if len(box)!=4 or any(not isinstance(v,(int,float)) or isinstance(v,bool) or not math.isfinite(v) for v in box):raise ValueError('finite image bounds required')
        l,t,r,b=box;bl,bt,br,bb=bounds
        if not(bl<=l<r<=br and bt<=t<b<=bb):raise ValueError('sheet image outside drawing bounds')
        if not isinstance(asset.attribution,str) or not asset.attribution.strip():raise ValueError('image attribution required')
        if not isinstance(asset.provenance,Mapping) or not asset.provenance or any(not isinstance(k,str) or not isinstance(v,str) for k,v in asset.provenance.items()):raise ValueError('image string provenance required')
        # Validate text without interpreting provenance as links or resources.
        for text in (asset.attribution,*asset.provenance.keys(),*asset.provenance.values()):_printable(text)
        if any(l<other.bounds_mm[2] and r>other.bounds_mm[0] and t<other.bounds_mm[3] and b>other.bounds_mm[1] for other in result):raise ValueError('sheet images overlap')
        result.append(SheetImageAsset(asset.id,asset.png_bytes,box,asset.attribution,MappingProxyType(dict(asset.provenance))))
    return tuple(result)


@dataclass(frozen=True)
class ResolvedCompanySheetSet:
    set_id: str
    sheets: tuple[ResolvedCompanySheet,...]
    formats: tuple[str,...]
    profile_json: bytes
    job_json: bytes


def _logos(value, directory, *, reader=None):
    _object(value, {'icon','wordmark'}, 'logos')
    result={}
    from PIL import Image
    for name, path in value.items():
        if path is None:
            result[name]=None
            continue
        if not isinstance(path,str) or not path or '://' in path:
            raise ValueError(f'logos.{name}: supply a local PNG path, or null to clear')
        source=Path(path)
        if not source.is_absolute(): source=directory/source
        try:
            raw=source.read_bytes() if reader is None else reader(source)
            if len(raw)>8*1024*1024: raise ValueError('PNG exceeds 8 MiB')
            with Image.open(io.BytesIO(raw)) as im:
                if im.format!='PNG' or im.width*im.height>16_000_000: raise ValueError('bounded PNG required')
                im.verify()
        except (OSError,ValueError) as exc:
            raise ValueError(f'logos.{name}: cannot read valid local PNG {source}: {exc}') from exc
        result[name]=raw
    return result


def resolve_company_sheet_set(profile_path, job_path, *, _profile_raw=None, _job_raw=None, _logo_reader=None):
    """Read saved defaults and job overrides without mutating either file.

    Asset paths are relative to the file supplying that override. Explicit null
    clears a logo. Issue date/revision must come from the job, never the clock.
    """
    pp,jp=Path(profile_path),Path(job_path)
    # Internal source-bound producers can provide descriptor-admitted snapshots
    # without reopening mutable JSON paths. Ordinary callers retain old behavior.
    if _profile_raw is not None and type(_profile_raw) is not bytes:raise ValueError('profile snapshot must be bytes')
    if _job_raw is not None and type(_job_raw) is not bytes:raise ValueError('job snapshot must be bytes')
    pr=pp.read_bytes() if _profile_raw is None else _profile_raw
    jr=jp.read_bytes() if _job_raw is None else _job_raw
    profile,job=_decode(pr),_decode(jr)
    _xml_strings(profile);_xml_strings(job)
    _object(profile, {'version','fields','template','logos'}, 'profile', {'version','fields','template'})
    if profile['version']!='company-sheet-profile-v1': raise ValueError('unsupported company profile version')
    _object(job, {'version','set_id','fields','template','logos','date','revision','formats','sheets'}, 'job',
            {'version','set_id','date','revision','sheets'})
    if job['version']!='company-sheet-job-v1': raise ValueError('unsupported company sheet job version')
    identity=_identifier(job['set_id'],'set_id')
    fields={**_fields(profile['fields'],'profile.fields'),**_fields(job.get('fields',{}),'job.fields')}
    _object(profile['template'],DEFAULT_TEMPLATE,'profile.template')
    _object(job.get('template',{}),DEFAULT_TEMPLATE,'job.template')
    template=_template({**profile['template'],**job.get('template',{})})
    logos={**_logos(profile.get('logos',{}),pp.parent,reader=_logo_reader),**_logos(job.get('logos',{}),jp.parent,reader=_logo_reader)}
    issued=_date(job['date'],'date')
    revision=job['revision']
    if not isinstance(revision,str) or not revision.strip() or any(ord(c)<32 for c in revision):
        raise ValueError('revision: explicit nonempty single-line string required')
    formats=job.get('formats',['svg','pdf'])
    if not isinstance(formats,list) or not formats or any(not isinstance(f,str) for f in formats) or set(formats)-{'svg','pdf'} or len(set(formats))!=len(formats) or 'svg' not in formats:
        raise ValueError('formats: include svg, optionally pdf, without duplicates')
    if not isinstance(job['sheets'],list) or not job['sheets']: raise ValueError('sheets: nonempty ordered list required')
    sheets=[]; seen=set()
    for row in job['sheets']:
        _object(row, {'id','title','fields','logos','template'}, 'sheet', {'id','title'})
        sid=_identifier(row['id'],'sheet.id')
        if sid.casefold() in seen: raise ValueError('duplicate sheet id ignoring case')
        seen.add(sid.casefold())
        title=row['title']
        if not isinstance(title,str) or not title.strip() or any(ord(c)<32 for c in title): raise ValueError('sheet.title: nonempty single-line title required')
        _object(row.get('template',{}),DEFAULT_TEMPLATE,'sheet.template')
        _printable(title)
        t=_template({**template,**row.get('template',{})})
        effective={**fields,**_fields(row.get('fields',{}),'sheet.fields'),'date':issued,'revision':revision}
        assets={**logos,**_logos(row.get('logos',{}),jp.parent,reader=_logo_reader)}
        w,h,m,r=(t[k] for k in ('width_mm','height_mm','margin_mm','rail_width_mm'))
        sheets.append(ResolvedCompanySheet(sid,title,w,h,(m,m,w-m-r,h-m),
                      MappingProxyType(effective),MappingProxyType(t),tuple(sorted((k,v) for k,v in assets.items() if v is not None))))
    return ResolvedCompanySheetSet(identity,tuple(sheets),tuple(formats),pr,jr)


def _el(parent,tag,**attrs):
    return ET.SubElement(parent,f'{{{SVG}}}'+tag,{k.replace('_','-'):str(v) for k,v in attrs.items()})


def _rows(text, width, size, weight=400):
    _printable(text)
    result=[]; current=''
    for word in _WORD_WRAP_TOKEN_RE.findall(text):
        if _advance(word,size,weight)>width:
            raise ValueError('text token exceeds measured cell capacity; shorten or widen the rail')
        candidate=current+word
        if current and _advance(candidate,size,weight)>width:
            result.append(current);current=word
        else:current=candidate
    if current:result.append(current)
    return result


def _coord_num(attrib, key, default=0):
    number=float(attrib.get(key,default))
    if not math.isfinite(number): raise ValueError('body: nonfinite coordinate')
    return number


def _body_group_impl(body, bounds, *, collect_leaf_boxes=False):
    if '<!' in body: raise ValueError('body: declarations/entities are unsupported')
    try:root=ET.fromstring(body)
    except (ET.ParseError,TypeError) as exc:raise ValueError('body: supply a valid SVG g subtree') from exc
    allowed=_ALLOWED_BODY_ATTRS
    l,t,r,b=bounds
    svg_prefix=f'{{{SVG}}}'
    leaf_boxes=[] if collect_leaf_boxes else None
    for node in root.iter():
        raw_tag=node.tag
        tag=raw_tag.rsplit('}',1)[-1] if '}' in raw_tag else raw_tag
        allowed_attrs=allowed.get(tag)
        attrib=node.attrib
        if allowed_attrs is None or not allowed_attrs.issuperset(attrib):
            raise ValueError(f'body: unsupported {tag} element/attributes')
        for key,value in attrib.items():
            if key==XML_SPACE and value not in _XML_SPACE_VALUES:raise ValueError('body: invalid xml:space value')
            if (key=='fill' or key=='stroke') and not _HEX_COLOR_RE.fullmatch(value): raise ValueError('body: solid hex colors only')
            if key=='font-family' and value not in _SUPPORTED_FONT_FAMILIES: raise ValueError('body: unsupported font family')
        pad=_coord_num(attrib,'stroke-width',1 if 'stroke' in attrib else 0)/2
        if pad<0: raise ValueError('body: negative stroke width')
        box=None
        if tag=='rect':
            x=_coord_num(attrib,'x');y=_coord_num(attrib,'y');w=_coord_num(attrib,'width');h=_coord_num(attrib,'height')
            if w<0 or h<0: raise ValueError('body: negative rectangle size')
            box=(x,y,x+w,y+h)
        elif tag=='line':
            x1=_coord_num(attrib,'x1');x2=_coord_num(attrib,'x2');y1=_coord_num(attrib,'y1');y2=_coord_num(attrib,'y2')
            box=(x1 if x1<x2 else x2,y1 if y1<y2 else y2,x2 if x2>x1 else x1,y2 if y2>y1 else y1)
        elif tag=='circle':
            x=_coord_num(attrib,'cx');y=_coord_num(attrib,'cy');rad=_coord_num(attrib,'r')
            if rad<0: raise ValueError('body: negative radius')
            box=(x-rad,y-rad,x+rad,y+rad)
        elif tag=='polyline' or tag=='polygon':
            if attrib.get('stroke-linejoin','round')!='round':
                raise ValueError('body: joined strokes require stroke-linejoin=round')
            attrib['stroke-linejoin']='round'
            numbers=[float(v) for v in _POINTS_SPLIT_RE.split(attrib.get('points','').strip()) if v]
            if len(numbers)<4 or len(numbers)%2 or not all(math.isfinite(v) for v in numbers): raise ValueError('body: invalid points')
            box=(min(numbers[::2]),min(numbers[1::2]),max(numbers[::2]),max(numbers[1::2]))
        elif tag=='text':
            if len(node): raise ValueError('body: text must be plain text, no child spans')
            attrib.setdefault(XML_SPACE,'preserve')
            attrib.setdefault('font-size','3')
            attrib.setdefault('font-family','Liberation Sans')
            x=_coord_num(attrib,'x');y=_coord_num(attrib,'y');size=_coord_num(attrib,'font-size',3)
            if size<=0: raise ValueError('body: positive font size required')
            value=node.text or ''
            weight=int(attrib.get('font-weight','400'))
            if weight not in _SUPPORTED_FONT_WEIGHTS:raise ValueError('body: unsupported font weight')
            family=attrib.get('font-family','Liberation Sans')
            validate_sheet_text(value,font_family=family,font_weight=weight)
            _,actual,_,_=_font(family,weight)
            attrib['font-family']=actual
            scale=size/1000
            raw_len,raw_ink=_font_metrics_1000(family,weight,value)
            width=raw_len*scale
            ink0=raw_ink[0]*scale;ink1=raw_ink[1]*scale;ink2=raw_ink[2]*scale;ink3=raw_ink[3]*scale
            anchor=attrib.get('text-anchor','start')
            anchor_offset=_ANCHOR_OFFSETS.get(anchor)
            if anchor_offset is None: raise ValueError('body: invalid text anchor')
            x-=width*anchor_offset
            safety=size*.01
            box=(x+(ink0 if ink0<0 else 0)-safety,y+(ink1 if ink1<-size else -size),x+(ink2 if ink2>width else width)+safety,y+(ink3 if ink3>size*.3 else size*.3))
            transform=attrib.get('transform')
            if transform is not None:
                match=_ROTATE_TRANSFORM_RE.fullmatch(transform)
                if not match: raise ValueError('body: text transform must be rotate(+/-90|180|270 cx cy)')
                angle=math.radians(float(match.group(1)));cx,cy=float(match.group(2)),float(match.group(3))
                ca=math.cos(angle);sa=math.sin(angle)
                corners=((box[0],box[1]),(box[0],box[3]),(box[2],box[1]),(box[2],box[3]))
                rotated=[(cx+(px-cx)*ca-(py-cy)*sa,cy+(px-cx)*sa+(py-cy)*ca) for px,py in corners]
                box=(min(q[0] for q in rotated),min(q[1] for q in rotated),max(q[0] for q in rotated),max(q[1] for q in rotated))
        if box and (box[0]-pad<l or box[1]-pad<t or box[2]+pad>r or box[3]+pad>b):
            raise ValueError('body: content exceeds drawing_bounds_mm; paginate or move/resize content')
        if leaf_boxes is not None and tag!='g':
            leaf_boxes.append((box,pad))
        node.tag=svg_prefix+tag
    if root.tag!=f'{{{SVG}}}g': raise ValueError('body: root must be an SVG g group')
    if collect_leaf_boxes:
        return root, leaf_boxes
    return root


def _body_group(body, bounds):
    return _body_group_impl(body, bounds, collect_leaf_boxes=False)


def _body_group_with_leaf_boxes(body, bounds):
    return _body_group_impl(body, bounds, collect_leaf_boxes=True)


def render_company_sheet_svg(sheet, *, body_svg=None, images=(), vectors=()):
    """Compose the shared right rail and optional bounded consumer body."""
    t,f=sheet.template,sheet.fields
    w,h,m,r,i=(t[k] for k in DEFAULT_TEMPLATE)
    x=w-m-r; left=x+i; right=w-m-i; cw=right-left; top=m; rh=h-2*m
    root=ET.Element(f'{{{SVG}}}svg',{'width':f'{w}mm','height':f'{h}mm','viewBox':f'0 0 {w} {h}'})
    _el(root,'title').text=f'{sheet.id} | {sheet.title}'
    _el(root,'rect',x=m,y=m,width=w-2*m,height=h-2*m,fill='#ffffff',stroke='#161616',stroke_width=.35)
    for asset in _sheet_images(images,sheet.drawing_bounds_mm):
        l,t,r,b=asset.bounds_mm
        _el(root,'image',x=l,y=t,width=r-l,height=b-t,preserveAspectRatio='xMidYMid meet',
            href='data:image/png;base64,'+base64.b64encode(asset.png_bytes).decode())
    from .native_vectors import render_native_vector
    vectors=tuple(vectors)
    if len(vectors)>8 or len({v.id for v in vectors})!=len(vectors):raise ValueError('at most eight uniquely identified native vector components required')
    vector_bounds=[]
    for asset in vectors:
        subtree,receipt=render_native_vector(asset,sheet.drawing_bounds_mm)
        l,t,r,b=receipt['bounds_mm']
        if any(l<q[2] and r>q[0] and t<q[3] and b>q[1] for q in vector_bounds):raise ValueError('native vector viewports overlap')
        vector_bounds.append((l,t,r,b));root.append(subtree)
    if body_svg is not None: root.append(_body_group(body_svg,sheet.drawing_bounds_mm))
    _el(root,'line',x1=x,y1=top,x2=x,y2=h-m,stroke='#4a4a4a',stroke_width=.2)
    def yy(frac):return top+rh*frac
    def line(frac): _el(root,'line',x1=left,y1=yy(frac),x2=right,y2=yy(frac),stroke='#4a4a4a',stroke_width=.15)
    def text(value,frac,size=2.8,weight=400,max_lines=1,xx=None,width=None,context='static label'):
        # Paper zones may grow taller, but a fixed-width rail must not
        # inflate its type indefinitely. Retain reference physical sizes on
        # larger sheets; smaller-sheet proportions stay backward compatible.
        size*=min(1.0,rh/595.488888888)
        try:rows=_rows(value,cw if width is None else width,size,weight)
        except ValueError as exc:raise ValueError(f'sheet {sheet.id}: title-block {context}: {exc}') from exc
        if len(rows)>max_lines: raise ValueError(f'sheet {sheet.id}: title-block {context} text overflows {max_lines}-line cell: {value!r}; shorten text or widen rail')
        for j,row in enumerate(rows):
            font,_,_,_=_font('Liberation Sans',weight)
            bearing=min(0,font.getbbox(row,anchor='ls')[0])*size/1000
            element=_el(root,'text',x=(left if xx is None else xx)-bearing,y=yy(frac)+j*size*1.35,font_family=_font('Liberation Sans',weight)[1],font_size=size,font_weight=weight,fill='#161616')
            element.set(XML_SPACE,'preserve');element.text=row
    def field(key,frac,**kwargs):text(f.get(key,''),frac,context='field '+key,**kwargs)
    text('PROJECT / LOCATION',.017,3,500)
    field('project',.040,size=5.5,weight=600,max_lines=2)
    field('client',.082,size=3.6)
    field('address',.096,size=3.8)
    field('city',.109,size=3.8)
    for frac in (.118,.363,.651,.790,.944):line(frac)
    from PIL import Image
    for name,raw in sheet.logos:
        with Image.open(io.BytesIO(raw)) as image: iw,ih=image.size
        slot_y,slot_h=(.130,.124) if name=='icon' else (.260,.040)
        lw=min(cw*.90,rh*slot_h*iw/ih);lh=lw*ih/iw
        _el(root,'image',x=left+(cw-lw)/2,y=yy(slot_y),width=lw,height=lh,
            preserveAspectRatio='xMidYMid meet',href='data:image/png;base64,'+base64.b64encode(raw).decode())
    for key,frac in zip(('company','license','phone','email','company_address','company_city'),(.308,.320,.330,.340,.350,.360)):
        field(key,frac,size=2.75,weight=600)
    text('DRAWINGS ISSUE',.666,size=5.8,weight=500)
    field('issue',.683,size=2.6)
    text('DATE',.697,size=2.8);text('DESCRIPTION',.697,size=2.8,xx=left+cw*.30,width=cw*.50)
    text('REV',.697,size=2.8,xx=left+cw*.88,width=cw*.12)
    for frac in (.702,.724,.746,.768,.790):line(frac)
    text(f['date'],.716,size=2.3,width=cw*.29,context='field date')
    field('revision_description',.716,size=2.3,xx=left+cw*.30,width=cw*.56)
    text(f['revision'],.716,size=2.5,xx=left+cw*.88,width=cw*.12,context='field revision')
    for label,key,frac in [('DATE','date',.837),('DRAWN','drawn_by',.847),('CHECKED','checked_by',.857),('PROJECT NO.','project_number',.867),('SCALE','scale',.877)]:
        text(label,frac,size=2.7,width=cw*.35)
        field(key,frac,size=2.5,xx=left+cw*.37,width=cw*.63)
        line(frac+.003)
    text('SHEET TITLE',.904,size=2.8)
    text(sheet.title,.920,size=3.3,weight=500,max_lines=2,context='sheet title')
    text('SHEET NO.',.955,size=2.8)
    text(sheet.id,.995,size=22,weight=600,context='sheet ID')
    result=ET.tostring(root,encoding='unicode')
    ET.fromstring(result)  # Final well-formed XML check before successful output.
    return result


def _owned_svg_text(node):
    """Text and direct child tails use this element's effective font.

    A tspan's own text has its own cascade; its tail returns to its parent's
    cascade, including when that parent has no leading node.text at all.
    """
    return (node.text or '')+''.join(child.tail or '' for child in node)


def _pdf(sheets, svgs, title):
    cairo,ffi,pypdf=_dependencies()
    writer=pypdf.PdfWriter();writer.add_metadata({'/Title':title,'/Producer':'oabm company sheets'})
    pages=[]
    for sheet,svg in zip(sheets,svgs):
        reader=pypdf.PdfReader(io.BytesIO(cairo.svg2pdf(bytestring=svg.encode(),unsafe=False)),strict=True)
        page=reader.pages[0]
        if len(reader.pages)!=1 or abs(float(page.mediabox.width)-sheet.width_mm*72/25.4)>.01 or abs(float(page.mediabox.height)-sheet.height_mm*72/25.4)>.01:
            raise ValueError('PDF physical page dimensions differ from resolved sheet')
        text=' '.join((page.extract_text() or '').split())
        if sheet.id not in text: raise ValueError('PDF sheet identity text missing')
        expected_fonts=set()
        for element in ET.fromstring(svg).iter():
            if element.tag not in {f'{{{SVG}}}text',f'{{{SVG}}}tspan'}:continue
            if _owned_svg_text(element).strip():
                expected_fonts.add(_font(element.get('font-family','Liberation Sans'),int(element.get('font-weight','400')))[3])
        actual_fonts={_FONT_SUBSET_PREFIX_RE.sub('',str(font.get_object()['/BaseFont']).removeprefix('/'))
                      for font in page['/Resources'].get('/Font',{}).values()}
        if actual_fonts!=expected_fonts:
            raise ValueError(f'PDF font substitution: expected {sorted(expected_fonts)}, embedded {sorted(actual_fonts)}; install matching fonts before delivery')
        writer.add_page(page);writer.add_outline_item(sheet.id,len(pages))
        pages.append({'sheet_id':sheet.id,'svg_sha256':_sha(svg.encode()),'width_mm':sheet.width_mm,'height_mm':sheet.height_mm,'embedded_fonts':sorted(actual_fonts)})
    out=io.BytesIO();writer.write(out)
    return out.getvalue(),{'pages':pages,'CairoSVG':cairo.__version__,'cairo':ffi.cairo_version_string(),'pypdf':pypdf.__version__}


def _used_font_faces(svgs):
    """Bind only actual rendered-text faces; never probe unrelated aliases."""
    used={(node.get('font-family','Liberation Sans'),int(node.get('font-weight','400')))
          for svg in svgs for node in ET.fromstring(svg).iter() if node.tag in {f'{{{SVG}}}text',f'{{{SVG}}}tspan'} and _owned_svg_text(node).strip()}
    result=[]
    for family,weight in sorted(used):
        font,actual,_,postscript=_font(family,weight)
        result.append({'svg_family':family,'weight':weight,'resolved_family':actual,
                       'postscript_name':postscript,'sha256':font._oabm_font_sha256})
    return result


def create_company_sheet_set(profile_path, job_path, *, output_directory, bodies=None, images=None, vectors=None):
    """Publish a fresh delivery; never modify profile/job defaults or existing output.

    Caller must exclusively own attempt contents throughout generation. Rename
    publishes a verified packet atomically; it does not defeat external writers.
    Bodies are bounded engine-produced SVG groups, not arbitrary SVG documents.
    """
    resolved=resolve_company_sheet_set(profile_path,job_path)
    bodies={} if bodies is None else dict(bodies)
    if set(bodies)-{s.id for s in resolved.sheets}: raise ValueError('body references unknown sheet id')
    images={} if images is None else {key:tuple(value) for key,value in images.items()}
    if set(images)-{s.id for s in resolved.sheets}:raise ValueError('image references unknown sheet id')
    images={s.id:_sheet_images(images.get(s.id,()),s.drawing_bounds_mm) for s in resolved.sheets}
    vectors={} if vectors is None else dict(vectors)
    if set(vectors)-{s.id for s in resolved.sheets}:raise ValueError('native vector references unknown sheet id')
    vectors={s.id:tuple(vectors.get(s.id,())) for s in resolved.sheets}
    # Resolve layout/overflow and snapshot assets before reserving an attempt.
    svgs=[render_company_sheet_svg(s,body_svg=bodies.get(s.id),images=images[s.id],vectors=vectors[s.id]) for s in resolved.sheets]
    attempt=Path(output_directory).absolute();attempt.parent.mkdir(parents=True,exist_ok=True);attempt.mkdir()
    pending=attempt/'.pending';pending.mkdir();stage='snapshot'
    try:
        files=[]
        def write(name,data):
            path=pending/name;path.parent.mkdir(parents=True,exist_ok=True)
            with path.open('xb') as stream:stream.write(data)
            files.append({'path':name,'bytes':len(data),'sha256':_sha(data)})
        write('inputs/profile.json',resolved.profile_json);write('inputs/job.json',resolved.job_json)
        rows=[]
        for number,(sheet,svg) in enumerate(zip(resolved.sheets,svgs),1):
            stage=f'sheet {sheet.id}'
            write(f'sheets/{number:03d}-{sheet.id}.svg',svg.encode())
            if sheet.id in bodies: write(f'inputs/bodies/{sheet.id}.svg',bodies[sheet.id].encode())
            assets={}
            for name,raw in sheet.logos:
                path=f'inputs/assets/{_sha(raw)}.png'
                if not (pending/path).exists():write(path,raw)
                assets[name]=path
            image_rows=[]
            for image in images[sheet.id]:
                path=f'inputs/assets/{_sha(image.png_bytes)}.png'
                if not (pending/path).exists():write(path,image.png_bytes)
                image_rows.append({'id':image.id,'path':path,'sha256':_sha(image.png_bytes),'bounds_mm':list(image.bounds_mm),'attribution':image.attribution,'provenance':dict(image.provenance)})
            vector_rows=[]
            from .native_vectors import render_native_vector
            for vector in vectors[sheet.id]:
                _,binding=render_native_vector(vector,sheet.drawing_bounds_mm)
                path=f'inputs/native-vectors/{_sha(vector.svg_bytes)}.svg'
                if not (pending/path).exists():write(path,vector.svg_bytes)
                vector_rows.append({'id':vector.id,'path':path,'origin_mm':list(vector.origin_mm),
                                    'provenance':json.loads(vector.provenance_json),'binding':binding})
            rows.append({**({'vectors':vector_rows} if vector_rows else {}),'images':image_rows,'id':sheet.id,'title':sheet.title,'fields':dict(sheet.fields),'template':dict(sheet.template),
                         'drawing_bounds_mm':sheet.drawing_bounds_mm,'logos':assets,'has_body':sheet.id in bodies})
        write('resolved-sheets.json',_json(rows))
        # Portable editable inputs point only at retained assets. Original exact
        # inputs remain alongside them for provenance and private editing.
        first=resolved.sheets[0]
        portable_profile={'version':'company-sheet-profile-v1','fields':{},'template':dict(first.template)}
        portable_job={'version':'company-sheet-job-v1','set_id':resolved.set_id,
                      'date':first.fields['date'],'revision':first.fields['revision'],
                      'formats':list(resolved.formats),'sheets':[]}
        for row in rows:
            portable_job['sheets'].append({'id':row['id'],'title':row['title'],
                'fields':{k:v for k,v in row['fields'].items() if k not in {'date','revision'}},
                'template':row['template'],'logos':{k:v.removeprefix('inputs/') for k,v in row['logos'].items()}})
        write('inputs/profile-portable.json',_json(portable_profile))
        write('inputs/job-portable.json',_json(portable_job))
        pdf=None
        if 'pdf' in resolved.formats:
            stage='PDF';raw,pdf=_pdf(resolved.sheets,svgs,resolved.set_id);write('sheet-set.pdf',raw)
        manifest={'version':'company-sheet-delivery-v1','set_id':resolved.set_id,'sheet_order':[s.id for s in resolved.sheets],
                  'engineering_approval':False,'status':'presentation_only','pdf':pdf,'files':files,'runtime':_runtime(),
                  'font_faces':_used_font_faces(svgs),
                  'limitations':['Supplied text is not approval evidence.','Conservative text capacity checks require independent visual/font QA.',
                                 'Original inputs and portable editable inputs are both retained; keep private deliveries private.']}
        for row in files:
            if _sha((pending/row['path']).read_bytes())!=row['sha256']: raise ValueError('output changed before publication')
        if {p.relative_to(pending).as_posix() for p in pending.rglob('*') if p.is_file()}!={r['path'] for r in files}: raise ValueError('unexpected pending file')
        write('MANIFEST.json',_json(manifest))
        os.rename(pending,attempt/'delivery');return attempt/'delivery'
    except Exception as exc:
        try:(attempt/'failure.json').write_bytes(_json({'stage':stage,'error_type':type(exc).__name__}))
        except OSError:pass
        raise BlankSheetSetError(attempt,stage,exc) from exc


def assert_company_delivery_matches(delivery, resolved, *, job_json=None):
    """Bind shared output to the caller's detached preflight inputs and assets."""
    root=Path(delivery)
    if ((root/'inputs/profile.json').read_bytes()!=resolved.profile_json or
        (root/'inputs/job.json').read_bytes()!=(resolved.job_json if job_json is None else job_json)):
        raise ValueError('company inputs changed during sheet production')
    rows=_decode((root/'resolved-sheets.json').read_bytes())
    if len(rows)!=len(resolved.sheets):raise ValueError('company inputs changed during sheet production')
    for sheet,row in zip(resolved.sheets,rows,strict=True):
        assets={name:f'inputs/assets/{_sha(raw)}.png' for name,raw in sheet.logos}
        expected={'id':sheet.id,'title':sheet.title,'fields':dict(sheet.fields),
                  'template':dict(sheet.template),'drawing_bounds_mm':list(sheet.drawing_bounds_mm),'logos':assets}
        if any(row.get(key)!=value for key,value in expected.items()):
            raise ValueError('company inputs changed during sheet production')
        for name,raw in sheet.logos:
            if (root/assets[name]).read_bytes()!=raw:raise ValueError('company inputs changed during sheet production')


def rebuild_company_sheet_set(delivery, *, output_directory):
    """Verify retained receipts and rerun the same composition API portably."""
    root=Path(delivery).resolve()
    manifest=_decode((root/'MANIFEST.json').read_bytes())
    receipts={}
    def retained_path(name):
        if not isinstance(name,str):raise ValueError('invalid retained path')
        relative=Path(name)
        if relative.is_absolute() or '..' in relative.parts or relative.as_posix()!=name:raise ValueError('invalid retained path')
        path=root/relative
        if any((root/Path(*relative.parts[:n])).is_symlink() for n in range(1,len(relative.parts)+1)) or not path.resolve().is_relative_to(root):raise ValueError('retained path escapes delivery')
        return path
    for row in manifest['files']:
        if row['path'] in receipts:raise ValueError('duplicate receipt path')
        receipts[row['path']]=row
        raw=retained_path(row['path']).read_bytes()
        if len(raw)!=row['bytes'] or _sha(raw)!=row['sha256']: raise ValueError('retained input/output receipt mismatch')
    def receipted(name):
        if name not in receipts:raise ValueError(f'unreceipted retained input: {name}')
        return retained_path(name)
    for path in retained_path('inputs').rglob('*'):
        if path.is_symlink():raise ValueError('retained input symlinks are refused')
        if path.is_file() and path.relative_to(root).as_posix() not in receipts:
            raise ValueError('unreceipted retained input refused')
    profile_path=receipted('inputs/profile-portable.json')
    job_path=receipted('inputs/job-portable.json')
    profile=_decode(profile_path.read_bytes());job=_decode(job_path.read_bytes())
    if not isinstance(profile,dict) or not isinstance(job,dict) or not isinstance(job.get('sheets'),list):
        raise ValueError('invalid portable profile/job')
    for owner in [profile,job,*job['sheets']]:
        if not isinstance(owner,dict) or not isinstance(owner.get('logos',{}),dict):
            raise ValueError('invalid portable logo owner')
        for value in owner.get('logos',{}).values():
            if value is None:continue
            if not isinstance(value,str) or not _ASSET_PNG_PATH_RE.fullmatch(value):
                raise ValueError('portable logo must be a receipted content-addressed asset')
            name='inputs/'+value
            receipted(name)
            if receipts[name]['sha256']!=Path(value).stem:raise ValueError('portable logo asset hash mismatch')
    rows=_decode(receipted('resolved-sheets.json').read_bytes())
    bodies={}
    for row in rows:
        identity=_identifier(row['id'],'sheet.id')
        if row['has_body']:
            bodies[identity]=receipted(f'inputs/bodies/{identity}.svg').read_text()
    images={}
    vectors={}
    for row in rows:
        assets=[]
        for image in row.get('images',()):
            digest=image.get('sha256')
            if not isinstance(digest,str) or not _SHA256_HEX_RE.fullmatch(digest):raise ValueError('invalid image SHA256')
            name=image.get('path')
            if name!=f'inputs/assets/{digest}.png' or name not in receipts:raise ValueError('image must reference its receipted retained asset')
            receipt=receipts[name]
            if receipt['sha256']!=digest:raise ValueError('image SHA256 differs from receipt')
            raw=retained_path(name).read_bytes()
            if _sha(raw)!=digest or len(raw)!=receipt['bytes']:raise ValueError('retained image receipt mismatch')
            assets.append(SheetImageAsset(image['id'],raw,tuple(image['bounds_mm']),image['attribution'],image['provenance']))
        images[row['id']]=tuple(assets)
        from .native_vectors import NativeViewAsset
        native=[]
        for vector in row.get('vectors',()):
            digest=vector['provenance']['svg_sha256'];name=vector['path']
            if name!=f'inputs/native-vectors/{digest}.svg':raise ValueError('native vector must use its content-addressed retained path')
            raw=receipted(name).read_bytes()
            if _sha(raw)!=digest:raise ValueError('native vector retained hash mismatch')
            native.append(NativeViewAsset(vector['id'],raw,tuple(vector['origin_mm']),json.dumps(vector['provenance'],sort_keys=True).encode()))
        vectors[row['id']]=tuple(native)
    return create_company_sheet_set(profile_path,job_path,
                                    output_directory=output_directory,bodies=bodies,images=images,vectors=vectors)


def update_company_profile(profile_path, changes_path, *, expected_sha256):
    """Explicit defaults mutation with optimistic guard and retained previous JSON."""
    path=Path(profile_path);raw=path.read_bytes()
    if _sha(raw)!=expected_sha256: raise ValueError('profile changed; inspect current defaults before updating')
    profile=_decode(raw)
    _xml_strings(profile)
    _object(profile,{'version','fields','template','logos'},'profile',{'version','fields','template'})
    if profile['version']!='company-sheet-profile-v1': raise ValueError('unsupported company profile version')
    changes=_decode(Path(changes_path).read_bytes())
    _xml_strings(changes)
    _object(changes,{'fields','template','logos'},'changes')
    merged=dict(profile)
    for key,value in changes.items():
        if not isinstance(value,dict): raise ValueError('profile changes must be objects')
        merged[key]={**profile.get(key,{}),**value}
    _fields(merged['fields'],'profile.fields');_template(merged['template']);_logos(merged.get('logos',{}),path.parent)
    backup=path.with_name(path.name+'.'+expected_sha256+'.bak')
    if backup.exists() and backup.read_bytes()!=raw: raise ValueError('existing profile backup differs; inspect it before updating')
    if not backup.exists():
        with backup.open('xb') as stream:stream.write(raw)
    temporary=path.with_name(path.name+'.pending')
    created=False
    try:
        with temporary.open('xb') as stream:
            created=True
            stream.write(_json(merged))
        if _sha(path.read_bytes())!=expected_sha256: raise ValueError('profile changed during update')
        os.replace(temporary,path)
    finally:
        if created: temporary.unlink(missing_ok=True)
    return _sha(path.read_bytes())


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='command',required=True)
    create=sub.add_parser('create');create.add_argument('profile');create.add_argument('job');create.add_argument('output_directory')
    rebuild=sub.add_parser('rebuild');rebuild.add_argument('delivery');rebuild.add_argument('output_directory')
    update=sub.add_parser('update-defaults');update.add_argument('profile');update.add_argument('changes');update.add_argument('--expected-sha256',required=True)
    args=parser.parse_args(argv)
    try:
        result=(create_company_sheet_set(args.profile,args.job,output_directory=args.output_directory) if args.command=='create'
                else rebuild_company_sheet_set(args.delivery,output_directory=args.output_directory) if args.command=='rebuild'
                else update_company_profile(args.profile,args.changes,expected_sha256=args.expected_sha256))
    except (ValueError,OSError,ImportError) as exc:parser.exit(1,str(exc)+'\n')
    print(result);return 0

if __name__=='__main__':raise SystemExit(main())
