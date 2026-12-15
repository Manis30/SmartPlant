from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, PageBreak, Flowable
from pathlib import Path

OUT=Path(r'D:\smartplant\docs\SmartPlant_Current_System_Workflow_and_Agent_Architecture_Visual.pdf')

class Diagram(Flowable):
    def __init__(self,title,labels):
        Flowable.__init__(self); self.title=title; self.labels=labels; self.width=180*mm; self.height=70*mm
    def draw(self):
        c=self.canv; c.setFillColor(colors.HexColor('#1f4e79')); c.setFont('Helvetica-Bold',11); c.drawString(0,self.height-10,self.title)
        w=32*mm; h=14*mm; gap=7*mm; y=32*mm
        for i,label in enumerate(self.labels):
            x=i*(w+gap); c.setFillColor(colors.HexColor(['#d9eaf7','#e2f0d9','#fff2cc','#fce4d6','#e4dfec'][i%5])); c.roundRect(x,y,w,h,3*mm,fill=1); c.setFillColor(colors.HexColor('#17365d')); c.setFont('Helvetica',7); c.drawCentredString(x+w/2,y+h/2,label)
            if i < len(self.labels)-1: c.setStrokeColor(colors.HexColor('#4472c4')); c.line(x+w,y+h/2,x+w+gap,y+h/2)

styles=getSampleStyleSheet(); styles['Title'].textColor=colors.HexColor('#1f4e79'); styles['Heading1'].textColor=colors.HexColor('#1f4e79')
story=[Paragraph('SmartPlant: Current System Workflow and Agent Architecture',styles['Title']),Paragraph('Visual team-sharing edition',styles['Heading2']),Spacer(1,8),Paragraph('SmartPlant coordinates Utilities and Equipment, Energy, Workforce, and EHS evidence into one accountable recovery workflow. It is advisory only and never operates PLC, SCADA, interlocks, CCTV, HRMS assignments, or vendor dispatch.',styles['BodyText']),Spacer(1,8),Diagram('Integrated system overview',['Plant systems','Trust gate','Domain agents','Coordinator','Verification and value']),Paragraph('Figure 1. System overview',styles['BodyText']),PageBreak(),Paragraph('Event-to-recovery workflow',styles['Heading1']),Diagram('One operational recovery loop',['Signal','Validate','Persist','Assess','Correlate','Rank','Approve and execute','Verify and close']),Paragraph('Figure 2. Event-to-recovery workflow',styles['BodyText']),PageBreak(),Paragraph('Agent responsibilities',styles['Heading1']),Diagram('Domain agents feed one deterministic coordinator',['Utilities','Energy','Workforce','EHS','Coordinator and ranker','Verification and ledger']),Paragraph('Figure 3. Agent boundary and responsibility flow',styles['BodyText']),PageBreak(),Paragraph('How the system works',styles['Heading1']),Paragraph('A source signal enters through an authenticated intake route. SmartPlant validates plant scope, timestamp, freshness, quality, provenance, and idempotency. The relevant deterministic agent produces evidence-backed findings. The coordinator attaches related events to one operational case, reassesses impact, and asks the ranker to reject unsafe or infeasible options before scoring feasible recovery choices. Restricted actions require identity-bound human approval. Actions are tracked through execution and bounded recovery verification. A case closes only after sustained fresh evidence passes. Estimated, measured, verified, and unavailable business values remain separate.',styles['BodyText']),Spacer(1,8),Paragraph('Current implementation includes RLS and runtime-role hardening, event idempotency, MES transition evidence, live-plant readiness, workforce eligibility, case correlation, EHS clearance controls, action authorization, energy value integrity, sustained verification windows, absolute recovery ranking references, service-account lifecycle, queue diagnostics, explicit operating modes, shift-handover acknowledgement, and manual issue reporting. Real plant integrations, policies, credentials, baselines, and deployment database verification remain customer-specific.',styles['BodyText'])]
SimpleDocTemplate(str(OUT),pagesize=A4,rightMargin=15*mm,leftMargin=15*mm,topMargin=14*mm,bottomMargin=14*mm).build(story)
print(OUT)
