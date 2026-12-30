"""PDF reports."""
from io import BytesIO
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Spacer, Table, TableStyle, Paragraph, PageBreak
from sqlalchemy import select
from sqlalchemy.orm import Session
from ..core.deps import require_admin
from ..database import get_db
from ..models import Availability, Teacher, TimeSlot

router=APIRouter()

@router.get('/reports/guard-duty.pdf')
def guard_duty_report(request:Request,db:Session=Depends(get_db)):
    require_admin(request)
    """PDF document of scheduled Guard and Support Guard duties by teacher/session."""
    teachers=db.scalars(select(Teacher).order_by(Teacher.last_name,Teacher.first_name)).all()
    slots=db.scalars(select(TimeSlot).order_by(TimeSlot.id)).all()
    by_key={(x.teacher_id,x.timeslot_id):x.duty_type for x in db.scalars(select(Availability)).all()}
    output=BytesIO(); doc=SimpleDocTemplate(output,pagesize=landscape(A4),rightMargin=12*mm,leftMargin=12*mm,topMargin=12*mm,bottomMargin=12*mm)
    styles=getSampleStyleSheet(); story=[]; days=['Monday','Tuesday','Wednesday','Thursday','Friday']
    for number,teacher in enumerate(teachers):
        if number: story.append(PageBreak())
        guard=sum(1 for s in slots if by_key.get((teacher.id,s.id))=='GUARD'); support=sum(1 for s in slots if by_key.get((teacher.id,s.id))=='SUPPORT')
        story += [Paragraph('Guard duty report',styles['Title']),Paragraph(f'{teacher.first_name} {teacher.last_name} - Guard duties: {guard} - Support Guard duties: {support}',styles['Heading2']),Spacer(1,5*mm)]
        header=['Session']+days; rows=[header]
        for period in range(1,8):
            reference=next((s for s in slots if s.period_number==period),None)
            row=[f'{reference.start_time.strftime("%H:%M")}-{reference.end_time.strftime("%H:%M")}' if reference else f'Session {period}']
            for day in days:
                slot=next((s for s in slots if s.weekday==day and s.period_number==period),None)
                kind=by_key.get((teacher.id,slot.id)) if slot else None
                row.append('Guard' if kind=='GUARD' else 'Support' if kind=='SUPPORT' else '-')
            rows.append(row)
        table=Table(rows,colWidths=[31*mm]+[45*mm]*5)
        table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#1d4ed8')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('BACKGROUND',(0,1),(0,-1),colors.HexColor('#dbeafe')),('GRID',(0,0),(-1,-1),0.35,colors.HexColor('#94a3b8')),('ALIGN',(0,0),(-1,-1),'CENTER'),('FONTNAME',(0,0),(-1,0),'Helvetica-Bold'),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('FONTSIZE',(0,0),(-1,-1),9),('TOPPADDING',(0,0),(-1,-1),7),('BOTTOMPADDING',(0,0),(-1,-1),7)]))
        story.append(table)
    doc.build(story); output.seek(0)
    return StreamingResponse(output,media_type='application/pdf',headers={'Content-Disposition':'attachment; filename=guard-duty-report.pdf'})
