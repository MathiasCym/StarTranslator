"""Apply image-model readability proposals only after local collision/fit checks."""
import math
from .pptx_geometry import walk_shapes,bounds,IDENTITY,has_text_frame
from .pptx_layout import (Metrics,_defaults,_node,_paragraph_data,_placeholder_chain,_write_typography,
                          adjustable_paragraph,unchanged_paragraphs,estimate,through_last_text,EMU_PT)

A='http://schemas.openxmlformats.org/drawingml/2006/main'

def _area(a,b):
    return max(0,min(a[0]+a[2],b[0]+b[2])-max(a[0],b[0]))*max(0,min(a[1]+a[3],b[1]+b[3])-max(a[1],b[1]))

def _number(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)

def _horizontal_alignments(frame,shape,slide,document):
    return {next((p.get('algn') for p in _defaults(paragraph,frame,shape,slide,document)
                  if p.get('algn') is not None),'l')
            for paragraph in frame.paragraphs if paragraph.text.strip()}


def _vertical_anchor(frame,shape,slide):
    return next((props.get('anchor') for body in [frame._txBody,*_placeholder_chain(shape,slide)]
                 if (props:=_node(body,'bodyPr')) is not None and props.get('anchor') is not None),'t')


def locked_axes(shape,slide,document):
    frame=shape.text_frame
    return (bool(_horizontal_alignments(frame,shape,slide,document)&{'ctr','r'}),
            _vertical_anchor(frame,shape,slide) in {'ctr','b'})


def _ink(shape,transform,slide,document,metrics,data=None,width=None,height=None,wrap=None):
    """Conservative text ink, rather than an empty overlapping frame."""
    frame=shape.text_frame
    x,y,w,h=[v/EMU_PT for v in bounds(shape,transform)]
    w,h=width if width is not None else w,height if height is not None else h
    left,right,top,bottom=[v/EMU_PT for v in (frame.margin_left,frame.margin_right,frame.margin_top,frame.margin_bottom)]
    inner=max(.1,w-left-right)
    data=data or _paragraph_data(frame,shape,slide,document)
    anchor=_vertical_anchor(frame,shape,slide)
    measured,widest,_=estimate(through_last_text(data) if anchor=='t' else data,inner*.975,metrics,
        wrap=frame.word_wrap is not False if wrap is None else wrap)
    y+=top
    if anchor in {'ctr','b'}:y+=max(0,h-top-bottom-measured)*(.5 if anchor=='ctr' else 1)
    x+=left
    alignments=_horizontal_alignments(frame,shape,slide,document)
    if alignments=={'ctr'}:x+=max(0,inner-widest)/2
    elif alignments=={'r'}:x+=max(0,inner-widest)
    return (x,y,widest,measured)


def apply_actions(document,issues,changed,native_pages,feedback=None,source_layout=None):
    """The model chooses the size and expansion; this code never invents either."""
    fixes=[];modified={}
    with Metrics() as metrics:
        for item in issues:
            if item.get('kind')!='readability':continue
            number=item['slide'];slide=document.slides[number-1]
            shapes=list(walk_shapes(slide.shapes,f'slide{number}'))
            match=next((s for s in shapes if s[0]==item.get('locator')),None)
            if not match:continue
            key,shape,transform=match
            if not has_text_frame(shape) or not shape.text.strip() or shape.rotation%360:continue
            # Group scaling is supported; rotated/flipped groups require an
            # inverse polygon fit rather than changing axis-aligned extents.
            if transform[1] or transform[2] or transform[0]<=0 or transform[3]<=0:continue
            x,y,w,h=[v/EMU_PT for v in bounds(shape,transform)]
            frame=shape.text_frame
            width,height=item.get('width',w),item.get('height',h)
            if not all(_number(v) for v in (width,height,item.get('font_size'))):continue
            # A model may round an unchanged side down. Preserve the space
            # already available instead of rejecting a useful expansion on the
            # other side; no extra area beyond old/model bounds is invented.
            width,height=max(w,width),max(h,height)
            width_locked,height_locked=locked_axes(shape,slide,document)
            if width_locked:width=w
            if height_locked:height=h
            if x<0 or y<0:continue
            if x+width>document.slide_width/EMU_PT-1 or y+height>document.slide_height/EMU_PT-1:continue
            props=frame._txBody.bodyPr
            if props.get('vert','horz')!='horz' or int(props.get('numCol','1'))!=1:continue
            data=_paragraph_data(shape.text_frame,shape,slide,document)
            source_data=(source_layout or {}).get(key,{}).get('data',[])
            protected=unchanged_paragraphs(data,source_data)
            current=max((st[1] for p,pieces,*_ in data if p._p not in protected and adjustable_paragraph(pieces)
                         for r,st in pieces if r.text.strip()),default=0)
            target=item['font_size']
            if not current or not min(current,12)<=target<=96:continue
            factor=target/current
            restore_spacing=item.get('restore_source_spacing') is True and len(source_data)==len(data)
            candidate=[]
            for index,(p,pieces,l,rr,i,sp,b) in enumerate(data):
                if p._p in protected:
                    candidate.append(data[index])
                    continue
                if adjustable_paragraph(pieces):
                    pieces=[(r,(st[0],st[1]*factor,*st[2:])) for r,st in pieces]
                elif restore_spacing and not p.text.strip():
                    original_pieces=source_data[index][1]
                    if len(original_pieces)==len(pieces):
                        pieces=[(r,(st[0],old[1],*st[2:])) for (r,st),(_,old) in zip(pieces,original_pieces)]
                candidate.append((p,pieces,l,rr,i,source_data[index][5] if restore_spacing else sp,b))
            wrap=item.get('wrap',frame.word_wrap is not False)
            if type(wrap) is not bool:continue
            if (abs(target-current)<=.25 and width<=w+.25 and height<=h+.25
                    and wrap==(frame.word_wrap is not False) and not (restore_spacing and candidate!=data)):continue
            inner_w=(width-(frame.margin_left+frame.margin_right)/EMU_PT)*.975
            inner_h=(height-(frame.margin_top+frame.margin_bottom)/EMU_PT)*.97
            if inner_w<=0 or inner_h<=0:continue
            fitted=through_last_text(candidate) if _vertical_anchor(frame,shape,slide)=='t' else candidate
            measured,widest,clipped=estimate(fitted,inner_w,metrics,wrap=wrap)
            if clipped or measured>inner_h:
                if feedback is not None:
                    unwrapped=max((estimate([row],float('inf'),metrics,wrap=False)[1]+row[2]+row[3]
                                   for row in fitted),default=widest)
                    feedback.append({'slide':number,'shape_id':shape.shape_id,'proposed_font_size':target,
                        'proposed_width':width,'proposed_height':height,'reason':'该字号在提议的文字框中放不下，请重新选择尺寸；可优先加宽以减少换行。',
                        'measured_min_height':round(measured/.97+(frame.margin_top+frame.margin_bottom)/EMU_PT+1,2),
                        'wrapping_enabled':wrap,'measured_min_width_without_wrapping':round(unwrapped/.975+(frame.margin_left+frame.margin_right)/EMU_PT+1,2),
                        'fixed_width':width_locked,'fixed_height':height_locked,
                        'hint':'保持文本框左上角与对齐位置；参考原稿每段坐标和页面可用区。'})
                continue
            before=(x,y,w,h);blocked=False
            old_ink=_ink(shape,transform,slide,document,metrics)
            new_ink=_ink(shape,transform,slide,document,metrics,candidate,width,height,wrap)
            native={v['id']:v for v in native_pages[number-1].get('shapes',[]) if isinstance(v.get('id'),int)}
            for peer_key,peer,matrix in shapes:
                if peer_key==key:continue
                rect=tuple(v/EMU_PT for v in bounds(peer,matrix))
                if has_text_frame(peer):
                    if not peer.text.strip():continue
                    info=native.get(peer.shape_id) if matrix==IDENTITY else None
                    rect=modified.get((number,peer_key)) or ((info['bound_x'],info['bound_y'],info['bound_width'],info['bound_height'])
                        if info else _ink(peer,matrix,slide,document,metrics))
                elif not (peer.has_table or peer.has_chart or peer.shape_type==13):continue
                # A picture already containing this entire text box is an
                # existing background. Foreground objects remain obstacles.
                elif _area(before,rect)>=w*h-.5:continue
                if (_area((x,y,width,height),rect)>_area(before,rect)+.5
                        or _area(new_ink,rect)>_area(old_ink,rect)+.5):blocked=True;break
            if blocked:
                if feedback is not None:feedback.append({'slide':number,'shape_id':shape.shape_id,
                    'reason':'提议的文字区域会新增遮挡其他文字或前景对象，请观察图像后重新选择可用区域。'})
                continue
            xf=shape._element.find(f'{{http://schemas.openxmlformats.org/presentationml/2006/main}}spPr/{{{A}}}xfrm')
            ext=None if xf is None else xf.find(f'{{{A}}}ext')
            if ext is None:continue
            before_extent=(int(ext.get('cx')),int(ext.get('cy')))
            after_extent=(round(width*EMU_PT/transform[0]),round(height*EMU_PT/transform[3]))
            # Only the model-approved text shape may change its validated extent.
            approved=getattr(document,'_star_visual_geometry',{})
            part=str(slide.part.partname).lstrip('/')
            entries=approved.setdefault(part,{})
            previous=entries.get(shape.shape_id,{})
            entries[shape.shape_id]={'before':previous.get('before',before_extent),'after':after_extent}
            document._star_visual_geometry=approved
            shape.width,shape.height=after_extent
            frame.word_wrap=wrap
            writable=[row for row in candidate if row[0]._p not in protected]
            if restore_spacing:
                # Absence in the original means inherit rather than keep a
                # direct spacing override written during the draft fit.
                for paragraph,_,*_,spacing,_ in writable:
                    ppr=_node(paragraph._p,'pPr')
                    for name in ('lnSpc','spcBef','spcAft'):
                        node=_node(ppr,name) if ppr is not None else None
                        if name not in spacing and node is not None:ppr.remove(node)
            _write_typography(writable,1,False,restore_spacing,0,True)
            from pptx.enum.text import MSO_AUTO_SIZE
            frame.auto_size=MSO_AUTO_SIZE.NONE
            modified[(number,key)]=new_ink
            for index in range(len(frame.paragraphs)):
                loc=f'{key}/p{index}'
                if loc not in changed:changed.append(loc)
            fixes.append({'slide':number,'locator':key,'font_size':target,'model_readability':True,
                'x':x,'y':y,'width':width,'height':height,'reason':item['reason']})
    return fixes
