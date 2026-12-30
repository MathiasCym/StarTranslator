"""Paragraph layout for screenshots where text occupies a single reading column."""
import re
from collections import Counter
from statistics import median

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from .pdf_image_ocr import paragraph_blocks
from .pdf_image_text import ImageFitError


def page_layout(image, ocr, scale, language):
    """Return a single text column only when the surrounding artwork is clear."""
    blocks = paragraph_blocks(ocr['lines'], language)
    if not blocks or len(ocr['lines']) < 2:
        return None
    lines = [tuple(round(v / scale) for v in line['box']) for line in ocr['lines']]
    x = min(a for a,_,_,_ in lines)
    y = min(t for _,t,_,_ in lines)
    right = max(e for _,_,e,_ in lines)
    bottom = max(f for _,_,_,f in lines)
    height = median(b-t for _,t,_,b in lines)
    if right-x < image.width*.55 or height < 6:
        return None
    if len(blocks) > 1:
        # A wrapped paragraph can contain punctuation that looks like a
        # list marker. Check its physical column before splitting it.
        from .pdf_reflow import join_lines
        pitch = median(b[1]-a[1] for a,b in zip(lines,lines[1:]))
        if pitch <= 0 or any(abs(a-x) > height*.5 for a,_,_,_ in lines):
            return None
        if any(abs(b[1]-a[1]-pitch) > height*.35 or right-a[2] > height*1.5
               for a,b in zip(lines,lines[1:])):
            return None
        text = blocks[0]['text']
        for block in blocks[1:]:
            text = join_lines(text, block['text'])
    else:
        if len(blocks[0]['lines']) < 2:
            return None
        text = blocks[0]['text']
    background = Counter(image.getpixel((i, 0)) for i in range(image.width)).most_common(1)[0][0]
    if background[3] < 250:
        return None
    # Subpixel antialiasing can leave coloured fringes that a grayscale mask misses.
    delta = ImageChops.difference(image, Image.new('RGBA', image.size, background))
    red, green, blue, _ = delta.split()
    contrast = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    mask = contrast.point(lambda p: 255 if p > 42 else 0)
    bounds = mask.getbbox()
    if not bounds:
        return None
    a,t,e,f = bounds
    if a < x-height*.25 or t < y-height*.25 or e > right+height*.25 or f > bottom+height*.25:
        return None
    # A flat screenshot can contain faint watermarks. Only remove foreground
    # pixels inside the source lines and keep the unprinted background intact.
    mask = mask.filter(ImageFilter.MaxFilter(3))
    clear = Image.new('L', image.size)
    for left,top,end,base in lines:
        box = (max(0,left-3),max(0,top-3),min(image.width,end+3),min(image.height,base+3))
        clear.paste(mask.crop(box),box)
    margin = min(x, image.width-right)
    return {'text':text, 'box':(x,y,image.width-margin,bottom),
            'clear':clear,'background':background,'height':height,
            'pitch':median(b[1]-a[1] for a,b in zip(lines,lines[1:]))}


def _wrap(value, font, width):
    if '\n' in value:
        return [row for part in value.splitlines() for row in _wrap(part, font, width)]
    tokens = re.findall(r'[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]|[^\s\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+|\s+', value)
    lines, line = [], ''
    for token in tokens:
        if line.strip() and font.getlength(line+token) > width:
            lines.append(line.rstrip())
            line = token.lstrip()
        else:
            line += token
    if line.strip():
        lines.append(line.rstrip())
    return lines


def render_paragraph(image, layout, value, target):
    from .image_translation import _font
    x,y,right,bottom = layout['box']
    height = layout['height']
    width = right-x
    for size in range(round(height*1.1), max(9,round(height*.55))-1,-1):
        font = _font(target, size, False)
        lines = _wrap(value, font, width)
        step = max(size*1.18, min(layout['pitch'], size*1.4))
        if lines and (len(lines)-1)*step+size <= bottom-y and max(font.getlength(s) for s in lines) <= width:
            break
    else:
        raise ImageFitError('译文过长，无法在原图中清晰排入。')
    output = image.copy()
    output.paste(layout['background'], mask=layout['clear'])
    draw = ImageDraw.Draw(output)
    pixels = image.crop(layout['clear'].getbbox()).getdata()
    choose = min if sum(layout['background'][:3]) > 382 else max
    foreground = choose(pixels, key=lambda p:sum(p[:3]))
    for i,line in enumerate(lines):
        draw.text((x,round(y+i*step)),line,font=font,fill=foreground,anchor='lt')
    return output
