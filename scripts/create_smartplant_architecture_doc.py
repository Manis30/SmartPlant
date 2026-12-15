from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT, WD_CELL_VERTICAL_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.enum.style import WD_STYLE_TYPE
from pathlib import Path

OUT = Path(r"D:\smartplant\docs\SmartPlant_Current_System_Workflow_and_Agent_Architecture.docx")

def shade(cell, fill):
    tcPr = cell._tc.get_or_add_tcPr(); shd = OxmlElement('w:shd'); shd.set(qn('w:fill'), fill); tcPr.append(shd)

def set_cell_text(cell, text, bold=False, color=None):
    cell.text = ''
    p = cell.paragraphs[0]
    r = p.add_run(str(text)); r.bold = bold
    if color: r.font.color.rgb = RGBColor.from_string(color)
    cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP

def table(doc, headers, rows):
    t = doc.add_table(rows=1, cols=len(headers)); t.alignment = WD_TABLE_ALIGNMENT.CENTER; t.style = 'Table Grid'
    for i,h in enumerate(headers): set_cell_text(t.rows[0].cells[i], h, True, 'FFFFFF'); shade(t.rows[0].cells[i], '1F4E78')
    for row in rows:
        cells=t.add_row().cells
        for i,v in enumerate(row): set_cell_text(cells[i], v)
    return t

def bullets(doc, items):
    for item in items:
        p=doc.add_paragraph(style='List Bullet'); p.add_run(item)

doc=Document(); sec=doc.sections[0]; sec.top_margin=Inches(.75); sec.bottom_margin=Inches(.7); sec.left_margin=Inches(.8); sec.right_margin=Inches(.8)
styles=doc.styles
for name in ['Normal','Body Text']:
    styles[name].font.name='Aptos'; styles[name].font.size=Pt(10.5)
styles['Normal'].paragraph_format.space_after=Pt(5); styles['Normal'].paragraph_format.line_spacing=1.08
styles['Title'].font.name='Aptos Display'; styles['Title'].font.size=Pt(24); styles['Title'].font.bold=True; styles['Title'].font.color.rgb=RGBColor(31,78,121)
for name in ['Heading 1','Heading 2','Heading 3']:
    styles[name].font.name='Aptos Display'; styles[name].font.color.rgb=RGBColor(31,78,121)

p=doc.add_paragraph(style='Title'); p.alignment=WD_ALIGN_PARAGRAPH.CENTER; p.add_run('SmartPlant')
p=doc.add_paragraph(); p.alignment=WD_ALIGN_PARAGRAPH.CENTER; r=p.add_run('Current System Workflow and Agent Architecture'); r.bold=True; r.font.size=Pt(16)
p=doc.add_paragraph(); p.alignment=WD_ALIGN_PARAGRAPH.CENTER; p.add_run('Team sharing document | Backend and agent implementation baseline').italic=True
doc.add_paragraph('SmartPlant is an advisory manufacturing-operations coordination platform. It connects Utilities and Equipment, Energy, Workforce, and EHS evidence into one plant-scoped recovery workflow. Its purpose is to help a manufacturer reduce production loss and complete recovery with accountable human decisions, not merely detect anomalies or answer chat questions.')

doc.add_heading('1. What SmartPlant does',1)
table(doc,['Capability','What it provides'],[
('Operational cases','Combines related events into one plant-scoped case with traceable evidence.'),
('Recovery coordination','Reassesses impact and produces feasible, structured recovery options.'),
('Approval control','Binds restricted actions to a policy version, plan hash, and authenticated identity.'),
('Execution tracking','Tracks owner, dependencies, deadlines, retries, failures, and completion evidence.'),
('Recovery verification','Requires fresh, good-quality evidence and sustained recovery windows before closure.'),
('Business value integrity','Separates estimated, measured, verified, and unavailable values.')])

doc.add_heading('2. End-to-end workflow',1)
steps=[
('1. Signal intake','MES, utilities telemetry, energy meters, workforce feeds, EHS reports, panel heartbeats, or a manual operator report enters an authenticated API.'),
('2. Trust gate','SmartPlant validates identity, plant scope, source scope, timestamps, freshness, schema, quality, provenance, and permanent idempotency.'),
('3. Durable event record','The accepted source event is stored with payload hash, source timestamp, server receive time, quality, and synthetic/live marker.'),
('4. Domain assessment','The relevant deterministic agent evaluates the evidence and returns findings, evidence references, and candidate recommendations.'),
('5. Case correlation','The coordinator attaches related evidence to an existing open case or opens a new case using plant, asset, line, zone, time, and domain relationships.'),
('6. Shared assessment','The coordinator evaluates safety, production, energy, workforce, vendor, cost, data freshness, dependencies, and approval requirements.'),
('7. Option ranking','Hard blockers run first. Feasible options receive transparent score components, reasons, evidence, owners, deadlines, and prerequisites.'),
('8. Action and approval','Digital reversible work may run only when allow-listed. Restricted work requires current, action-bound human approval.'),
('9. Verification','Fresh evidence is checked over a bounded window. A completed action or one recovery snapshot cannot close a live case.'),
('10. Value and closure','The case closes only after sustained checks pass. The impact ledger records defensible value and provenance.')]
table(doc,['Stage','How it works'],steps)

doc.add_heading('3. Architecture',1)
doc.add_paragraph('The application is layered so that models may explain structured decisions, but deterministic backend code owns permissions, calculations, eligibility, approvals, execution, and closure.')
table(doc,['Layer','Responsibility'],[
('API routers','Authentication, request validation, plant selection, and service invocation.'),
('Trust and intake services','Timestamp bounds, idempotency, payload hashes, provenance, and source-event persistence.'),
('Domain agents','Utilities, Energy, Workforce, EHS, and Production assessment only.'),
('Coordinator','Correlation, case lifecycle, action creation, approval linkage, notifications, and verification.'),
('Ranker','Hard constraints, deterministic scoring, blocked-option explanations, and ranking provenance.'),
('Adapters','Read-only contracts for MES, OPC-UA, meters, HRMS, CMMS, EHS, and synthetic sources.'),
('Database','Tenant-scoped records, forced PostgreSQL RLS, audit records, queue state, and impact ledger.'),
('Worker','Durable event processing, bounded retries, leases, dead-letter handling, and heartbeat reporting.')])

doc.add_heading('4. Agent responsibilities',1)
agents=[
('Utilities and Equipment Agent','Evaluates pressure, temperature, vibration, flow, steam, current, and power-factor readings; checks quality and freshness; follows asset dependencies; identifies affected lines; creates evidence-backed equipment options. It never operates equipment or clears hazards.'),
('Energy Agent','Evaluates supported meter boundaries, creates pending M&V records, compares matched baseline and post-action windows, applies minimum-detectable-savings rules, and distinguishes estimated, measured, no-savings, verified, and unavailable results.'),
('Workforce Agent','Checks current skills, certifications, expiry, roster freshness, shift, rest, overtime, vendor capacity, and configured economics. It recommends staffing responses but never writes HRMS assignments or dispatches vendors.'),
('EHS Agent','Processes incident and panel evidence, tracks CAPA and reinspection, validates permits, and enforces independent approval and clearer identity. Connectivity never proves a hazard is safe.'),
('Production Context Agent','Accepts timestamped MES state and counter observations, preserves MES-owned line state, records immutable line transitions, and supports measured output and recovery verification.'),
('Recovery Coordinator','Owns cross-domain case correlation, action and approval coordination, verification, retries, escalation, and closure.'),
('Recovery Option Ranker','Rejects unsafe or infeasible options before scoring and explains every score component and blocker.'),
('Verification and Impact Services','Measure sustained recovery and maintain honest business-value stages with source IDs, timestamps, units, and formulas.')]
for title, body in agents:
    p=doc.add_paragraph(); p.add_run(title+': ').bold=True; p.add_run(body)

doc.add_heading('5. Case and action lifecycle',1)
doc.add_paragraph('Cases preserve status when new evidence is correlated. Replays are idempotent and do not duplicate cases, findings, actions, approvals, or notifications.')
table(doc,['Object','Important states'],[
('Case','Opened, Plan Proposed, Pending Approval, Approved, In Execution, Pending Verification, Verifying, Verification Failed, Escalated, Closed'),
('Action','Pending Approval, Approved, In Execution, Completed, Failed, Superseded'),
('Verification','Observing, Passed, Failed, Blocked by stale or missing evidence'),
('Impact value','Estimated, Measured, Verified, Unavailable'),
('Ingest job','Queued, Processing, Retrying, Succeeded, Failed Terminal, Conflict Rejected')])

doc.add_heading('6. Safety, identity, and data boundaries',1)
bullets(doc,[
'SmartPlant is advisory only. It does not write PLC, SCADA, interlock, CCTV, HRMS assignment, or vendor-dispatch commands.',
'Live actions fail closed when policy, identity, permission, evidence, freshness, or configuration is missing.',
'Approval and audit records use issuer plus subject identity, never display names alone.',
'API and worker database identities are separated. Forced PostgreSQL RLS protects plant isolation.',
'Synthetic evidence is labelled and cannot support a live recovery claim.',
'A source event key is accepted once per plant and domain. A different replay payload becomes a conflict.',
'Server receive time is authoritative for freshness. Sender timestamps are bounded and validated.' ])

doc.add_heading('7. Current business value for manufacturers',1)
bullets(doc,[
'One operational case instead of disconnected domain alerts.',
'Traceable evidence from equipment, energy, workforce, production, and EHS systems.',
'Feasible recovery options that account for safety, skills, approvals, energy, dependencies, and cost.',
'Controlled follow-through with owners, deadlines, dependencies, retries, and escalation.',
'Defensible recovery verification instead of closure based on a button click.',
'Honest impact reporting that does not label estimates as measured production loss or verified savings.',
'Shift handover generation and accountable acknowledgement.',
'Manual issue reporting for plants that do not yet have complete integrations.',
'Operational diagnostics for workers, queue depth, dead letters, and expired leases.' ])

doc.add_heading('8. Current implementation status',1)
doc.add_paragraph('Implemented in the current backend baseline: runtime-role and RLS hardening, event idempotency, MES state protection, production transition evidence, live-plant provisioning, workforce eligibility, case correlation, EHS clearance controls, action authorization, energy value integrity, sustained verification windows, ranker v2 absolute references, service-account lifecycle, queue diagnostics, explicit operating modes, shift-handover acknowledgement, and manual issue reporting.')
doc.add_paragraph('Still dependent on customer deployment: real MES, HRMS, CMMS, meter, EHS, and vendor integrations; plant-specific thresholds and baselines; labour jurisdiction policies; approved action policies; production credentials; and administrator verification of deployed PostgreSQL roles and cross-plant isolation.')

doc.add_heading('9. Deployment responsibilities',1)
table(doc,['Team','Responsibilities'],[
('Plant engineering','Provide asset, line, dependency, MES, meter, and production-baseline data.'),
('Workforce and HR','Provide roster, skill, certification, shift, rest, overtime, and jurisdiction data.'),
('EHS','Define hazard authority, CAPA, reinspection, permit, and clearance policies.'),
('Plant management','Approve action policies, escalation rules, economics, and operational ownership.'),
('Platform and DBA','Provision runtime roles, validate RLS behavior, configure secrets, monitor workers, and operate backups.'),
('SmartPlant backend','Apply deterministic safety gates, preserve provenance, coordinate workflows, and expose readiness gaps.')])

doc.add_heading('10. Simple team summary',1)
doc.add_paragraph('SmartPlant receives plant evidence, proves whether the evidence is trustworthy, connects related signals into one operational case, evaluates practical recovery options, obtains the right human approval, tracks the work, verifies that the plant actually recovered, and records the business impact with evidence. Agents specialize in domain assessment. The coordinator owns the operational workflow. Deterministic backend code owns safety and accountability.')

footer=sec.footer.paragraphs[0]; footer.alignment=WD_ALIGN_PARAGRAPH.CENTER; footer.add_run('SmartPlant | Current System Workflow and Agent Architecture')
doc.save(OUT)
print(OUT)
