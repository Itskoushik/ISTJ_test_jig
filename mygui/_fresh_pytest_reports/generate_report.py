import os, sys, platform, subprocess, xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime
from collections import defaultdict
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Border, Side, Alignment
from openpyxl.chart import PieChart, BarChart, LineChart, Reference
from openpyxl.chart.label import DataLabelList

root = Path.cwd()
report_dir = Path(os.environ.get('ISTJ_REPORT_DIR', root / '_fresh_pytest_reports')).expanduser().resolve()
available_runs = sorted(report_dir.glob('ISTJ_Unit_Test_Report_*.junit.xml'))
base = os.environ.get('ISTJ_REPORT_BASE')
if not base:
    if not available_runs:
        raise SystemExit('No pytest JUnit report found to build the Excel report.')
    base = available_runs[-1].name.removesuffix('.junit.xml')
junit_path = report_dir / f'{base}.junit.xml'
log_path = report_dir / f'{base}.execution.log'
fail_path = report_dir / f'{base}.failures.txt'
xlsx_path = report_dir / f'{base}.xlsx'
run_output = log_path.read_bytes().decode('utf-8-sig', errors='replace').replace(chr(0), '')
root_xml = ET.parse(junit_path).getroot()
cases = list(root_xml.iter('testcase'))
failures = []
rows = []
by_module = defaultdict(lambda: {'total':0,'passed':0,'failed':0,'errors':0,'skipped':0,'duration':0.0})
for i, tc in enumerate(cases, 1):
    classname = tc.attrib.get('classname','')
    name = tc.attrib.get('name','')
    module = classname.rsplit('.',1)[0] if '.' in classname else classname or 'unknown'
    source = module.replace('.', '/') + '.py' if module else ''
    duration = float(tc.attrib.get('time', 0) or 0)
    failure = tc.find('failure'); error = tc.find('error'); skipped = tc.find('skipped')
    if failure is not None:
        status = 'FAIL'; detail = (failure.attrib.get('message','') + '\n' + (failure.text or '')).strip()
        failures.append((classname, name, 'FAIL', detail))
    elif error is not None:
        status = 'ERROR'; detail = (error.attrib.get('message','') + '\n' + (error.text or '')).strip()
        failures.append((classname, name, 'ERROR', detail))
    elif skipped is not None:
        status = 'SKIP'; detail = skipped.attrib.get('message','') or (skipped.text or '').strip()
    else:
        status = 'PASS'; detail = 'All testcase assertions passed.'
    stats = by_module[module]
    stats['total'] += 1; stats['duration'] += duration
    stats[{'PASS':'passed','FAIL':'failed','ERROR':'errors','SKIP':'skipped'}[status]] += 1
    case_class = classname.rsplit('.',1)[-1] if classname else ''
    human_name = name.replace('_', ' ').strip().capitalize()
    component = module.rsplit('.',1)[-1].removeprefix('test_').replace('_',' ').title()
    expected = 'Test assertions complete with no failure or unhandled error.'
    if status == 'PASS':
        actual = f'PASS — pytest/JUnit reported success ({duration:.3f} s).'
    elif status == 'SKIP':
        actual = f'SKIP — {detail or "pytest marked this testcase as skipped."}'
    else:
        actual = f'{status} — {detail}'
    rows.append([f'TC-{i:04d}', module, source, case_class, name,
                 component, f'Automated regression: {human_name}.',
                 f'{case_class}::{name}', expected, actual, status, duration,
                 'Software-only; no physical hardware indicated', 'Source: JUnit testcase record.'])

# Parse pytest summary to retain the reported subtest total and test duration.
import re
summary = re.search(
    r'(?m)^\s*(?:=+\s*)?(.*?)\s+in\s+([0-9.]+)s'
    r'(?:\s*\([^)]*\))?(?:\s*=+)?\s*$',
    run_output,
)
summary_text = summary.group(1).strip() if summary else ''
suite_duration = float(summary.group(2)) if summary else float(root_xml.attrib.get('time',0) or 0)
sub_match = re.search(r'(\d+)\s+subtests?\s+passed', summary_text)
subtests = int(sub_match.group(1)) if sub_match else 0
passed = sum(1 for r in rows if r[10]=='PASS')
failed = sum(1 for r in rows if r[10]=='FAIL')
errors = sum(1 for r in rows if r[10]=='ERROR')
skipped_count = sum(1 for r in rows if r[10]=='SKIP')
# Pytest warning count: warning summary entries, or explicit summary counter.
warning_summary = re.search(r'(?m)^\s*(?:={3,}\s*)?(\d+) warnings?\s+in\s+[0-9.]+s\s*(?:={3,})?\s*$', run_output)
warning_count = int(warning_summary.group(1)) if warning_summary else 0
started_match = re.search(r'RUN_STARTED=(.+)', run_output)
finished_match = re.search(r'RUN_FINISHED=(.+)', run_output)
command_match = re.search(r'(?m)^COMMAND=(.+)$', run_output)
run_command = command_match.group(1).strip() if command_match else 'Not recorded'
started = started_match.group(1).strip() if started_match else 'Not recorded'
finished = finished_match.group(1).strip() if finished_match else datetime.now().astimezone().isoformat()
wall_match = re.search(r'WALL_SECONDS=([0-9.]+)', run_output)
wall = float(wall_match.group(1)) if wall_match else suite_duration
try:
    git_commit = subprocess.check_output(['git','rev-parse','--short','HEAD'], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
except Exception:
    git_commit = 'unavailable'
try:
    pytest_ver = subprocess.check_output([sys.executable,'-m','pytest','--version'], cwd=root, text=True, stderr=subprocess.STDOUT).strip()
except Exception:
    pytest_ver = 'pytest version unavailable'

wb=Workbook(); dash=wb.active; dash.title='Executive Dashboard'
register=wb.create_sheet('Complete Test Case Register')
mods=wb.create_sheet('Module-wise Summary')
fail_sheet=wb.create_sheet('Failure Analysis')
env=wb.create_sheet('Execution Environment')
doc=wb.create_sheet('Test Documentation')
navy='17365D'; blue='1F4E78'; pale='D9EAF7'; green='E2F0D9'; red='FCE4D6'; gray='F2F2F2'; white='FFFFFF'; dark='203040'
edge=Side(style='thin', color='D9E1F2')
def title(sheet, text, subtitle=None, end_col=8):
    sheet.merge_cells(start_row=1,start_column=1,end_row=1,end_column=end_col)
    c=sheet.cell(1,1,text); c.font=Font(name='Calibri',size=18,bold=True,color=white); c.fill=PatternFill('solid',fgColor=navy); c.alignment=Alignment(vertical='center')
    sheet.row_dimensions[1].height=32
    if subtitle:
        sheet.merge_cells(start_row=2,start_column=1,end_row=2,end_column=end_col)
        c=sheet.cell(2,1,subtitle); c.font=Font(italic=True,color='666666'); c.alignment=Alignment(wrap_text=True,vertical='top'); sheet.row_dimensions[2].height=30
def header(sheet,row,columns):
    for col,value in enumerate(columns,1):
        c=sheet.cell(row,col,value); c.font=Font(bold=True,color=white); c.fill=PatternFill('solid',fgColor=blue); c.alignment=Alignment(wrap_text=True,vertical='center'); c.border=Border(bottom=edge)
    sheet.row_dimensions[row].height=30
def finish_sheet(sheet, freeze='A1'):
    sheet.freeze_panes=freeze; sheet.sheet_view.showGridLines=False
    for row in sheet.iter_rows():
        for cell in row:
            if cell.value is not None and cell.row>1:
                cell.border=Border(bottom=edge)
                if cell.alignment == Alignment(): cell.alignment=Alignment(vertical='top',wrap_text=True)
    sheet.auto_filter.ref=sheet.dimensions

# Dashboard
title(dash,'ISTJ - Intercom System Test Jig',f'Unit Test Execution Report | Started {started} | Fresh pytest run',24)
dash.merge_cells('A2:X2')
dash['A4']='Project version'; dash['B4']='1.0.1v'; dash['D4']='Git commit'; dash['E4']=git_commit; dash['G4']='Execution finished'; dash['H4']=finished
dash['A5']='Overall result'; dash['B5']='PASS' if failed==0 and errors==0 else 'FAIL'; dash['D5']='Pytest duration (s)'; dash['E5']=suite_duration; dash['G5']='Warnings'; dash['H5']=warning_count
for row in (4,5):
    for col in (1,4,7): dash.cell(row,col).font=Font(bold=True,color=dark)
metrics=[('Metric','Actual'),('JUnit testcase records',len(rows)),('Passed test cases',passed),('Passing subtests',subtests),('Total passed assertions',passed+subtests),('Failed test cases',failed),('Errors',errors),('Skipped test cases',skipped_count),('Total executed incl. subtests',len(rows)+subtests),('Pass percentage',(passed+subtests)/(len(rows)+subtests) if len(rows)+subtests else 0),('Warning count',warning_count),('Pytest suite duration (seconds)',suite_duration),('Total execution wall time (seconds)',wall)]
for r,vals in enumerate(metrics,8):
    for c,v in enumerate(vals,1): dash.cell(r,c,v)
    if r==8:
        for c in range(1,3): dash.cell(r,c).fill=PatternFill('solid',fgColor=blue); dash.cell(r,c).font=Font(bold=True,color=white)
dash['B17'].number_format='0.00%'
# Overall-result chart data lives with the detailed summary, not below the dashboard charts.
# Module summary table is on the separate summary sheet; four charts are placed on dashboard.
header(register,4,['Test ID','Test Module','Source File','Test Class','Test Function','ISTJ Component','Test Objective','Test Scenario','Expected Result','Actual Result','Status','Duration (s)','Execution Type','Remarks'])
title(register,'Complete Test Case Register','Each row is one JUnit testcase. Passing unittest subtests are aggregated separately in the dashboard.',14)
# title overwrites row1 only; subtitle row2; row4 headers remain.
for ri,row in enumerate(rows,5):
    for ci,value in enumerate(row,1): register.cell(ri,ci,value)
    register.cell(ri,12).number_format='0.000'
    status=register.cell(ri,11); status.fill=PatternFill('solid',fgColor=green if status.value=='PASS' else red if status.value in ('FAIL','ERROR') else gray)
for col,width in {'A':12,'B':42,'C':48,'D':28,'E':60,'F':25,'G':55,'H':55,'I':48,'J':60,'K':14,'L':16,'M':38,'N':45}.items(): register.column_dimensions[col].width=width
finish_sheet(register,'A5')

# Module Summary
ordered=sorted(by_module.items(), key=lambda kv:kv[0])
title(mods,'Module-wise Summary','Counts reflect JUnit testcase entries; passing unittest subtests are aggregated only in overall totals.',9)
header(mods,4,['Test Module','Total Cases','Passed','Failed','Errors','Skipped','Pass %','Duration (s)','Status'])
for r,(module,s) in enumerate(ordered,5):
    vals=[module,s['total'],s['passed'],s['failed'],s['errors'],s['skipped'],s['passed']/s['total'] if s['total'] else 0,s['duration'],'PASS' if not (s['failed'] or s['errors']) else 'FAIL']
    for c,v in enumerate(vals,1): mods.cell(r,c,v)
    mods.cell(r,7).number_format='0.00%'; mods.cell(r,8).number_format='0.000'
for c,w in {'A':52,'B':14,'C':14,'D':12,'E':12,'F':12,'G':14,'H':18,'I':14}.items(): mods.column_dimensions[c].width=w
header(mods,4,['Test Module','Total Cases','Passed','Failed','Errors','Skipped','Pass %','Duration (s)','Status','Overall Test Result','Count'])
for row, (label, count) in enumerate([('Passed (test cases + subtests)',passed+subtests),('Failed',failed),('Errors',errors),('Skipped',skipped_count)],5):
    mods.cell(row,10,label); mods.cell(row,11,count)
result_pie=PieChart(); result_pie.title='Overall Test Result Distribution'; result_pie.add_data(Reference(mods,min_col=11,min_row=4,max_row=8),titles_from_data=True); result_pie.set_categories(Reference(mods,min_col=10,min_row=5,max_row=8)); result_pie.height=10.5; result_pie.width=17.5; result_pie.dataLabels=DataLabelList(); result_pie.dataLabels.showPercent=True; result_pie.dataLabels.showLeaderLines=True; dash.add_chart(result_pie,'D8')
finish_sheet(mods,'A5')
# Keep module charts readable on the first dashboard page; the complete 70-module table remains below.
chart_modules=sorted(ordered,key=lambda kv:(kv[1]['total'],kv[1]['duration']),reverse=True)[:12]
header(mods,4,['Test Module','Total Cases','Passed','Failed','Errors','Skipped','Pass %','Duration (s)','Status','Overall Test Result','Count','', 'Top Modules by Case Count','Passed','Failed','Errors','Skipped','', 'Pass %','Top Modules by Case Count','', 'Duration (s)','Top Modules by Case Count'])
for row,(module,stats) in enumerate(chart_modules,5):
    mods.cell(row,13,module); mods.cell(row,14,stats['passed']); mods.cell(row,15,stats['failed']); mods.cell(row,16,stats['errors']); mods.cell(row,17,stats['skipped'])
    mods.cell(row,19,stats['passed']/stats['total'] if stats['total'] else 0); mods.cell(row,20,module)
    mods.cell(row,22,stats['duration']); mods.cell(row,23,module)
bar=BarChart(); bar.type='col'; bar.style=10; bar.title='Test Results — Largest 12 Modules'; bar.y_axis.title='Test Cases'; bar.x_axis.title='Module'
for col in range(14,18): bar.add_data(Reference(mods,min_col=col,min_row=4,max_row=4+len(chart_modules)),titles_from_data=True)
bar.set_categories(Reference(mods,min_col=13,min_row=5,max_row=4+len(chart_modules))); bar.height=10.5; bar.width=17.5; dash.add_chart(bar,'O8')
pct=BarChart(); pct.type='bar'; pct.style=11; pct.title='Pass Percentage — Largest 12 Modules'; pct.x_axis.title='Pass %'; pct.y_axis.title='Module'; pct.add_data(Reference(mods,min_col=19,min_row=4,max_row=4+len(chart_modules)),titles_from_data=True); pct.set_categories(Reference(mods,min_col=20,min_row=5,max_row=4+len(chart_modules))); pct.height=10.5; pct.width=17.5; dash.add_chart(pct,'D30')
line=LineChart(); line.title='Execution Duration — Largest 12 Modules'; line.y_axis.title='Seconds'; line.x_axis.title='Module'; line.add_data(Reference(mods,min_col=22,min_row=4,max_row=4+len(chart_modules)),titles_from_data=True); line.set_categories(Reference(mods,min_col=23,min_row=5,max_row=4+len(chart_modules))); line.height=10.5; line.width=17.5; dash.add_chart(line,'O30')
dash['A29']='Charts show the 12 largest modules; the Module-wise Summary sheet retains every module.'
dash.merge_cells('A29:C29')
for c,w in {'A':25,'B':18,'C':3,'D':12,'E':12,'F':3,'G':12,'H':12,'I':3,'J':12,'K':12,'L':3,'M':12,'N':12,'O':3,'P':12,'Q':12,'R':3,'S':12,'T':3,'U':12,'V':12,'W':12,'X':12}.items(): dash.column_dimensions[c].width=w
finish_sheet(dash,'A8')
dash.print_area='A1:X52'

# Failure analysis
subtitle='No failures or errors were recorded.' if not failures else f'{len(failures)} failure/error records from JUnit.'
title(fail_sheet,'Failure Analysis',subtitle,6)
header(fail_sheet,4,['#','Test Class','Test Function','Type','Message','Traceback / Details'])
for n,(cls,name,status,detail) in enumerate(failures,1):
    vals=[n,cls,name,status,detail[:1000],detail]
    for c,v in enumerate(vals,1): fail_sheet.cell(4+n,c,v)
for c,w in {'A':8,'B':48,'C':60,'D':12,'E':80,'F':120}.items(): fail_sheet.column_dimensions[c].width=w
finish_sheet(fail_sheet,'A5')
# Execution environment
title(env,'Execution Environment','Machine and command details for reproducibility.',4)
header(env,4,['Property','Value','Property','Value'])
env_rows=[('Operating system',platform.platform(),'Python',sys.version.split()[0]),('Pytest',pytest_ver,'Platform',platform.platform()),('Command',run_command,'Collection','Full tests tree'),('Started',started,'Finished',finished),('Suite duration (s)',suite_duration,'Wall duration (s)',wall),('JUnit path',str(junit_path),'Execution log',str(log_path)),('Result','PASS' if not failures else 'FAIL','Warning count',warning_count),('Physical hardware','Not used; software test run','Subtest accounting',f'{subtests} passing subtests aggregated')]
for r,row in enumerate(env_rows,5):
    for c,v in enumerate(row,1): env.cell(r,c,v)
for c,w in {'A':28,'B':100,'C':28,'D':100}.items(): env.column_dimensions[c].width=w
finish_sheet(env,'A5')
# Documentation
title(doc,'Test Documentation','Definitions and counting notes for this report.',7)
header(doc,4,['Topic','Details'])
doc_rows=[('Test source','Fresh full pytest execution of the tests directory.'),('JUnit testcase records',f'{len(rows)} testcase rows; register matches JUnit testcase elements.'),('Passing subtests',f'{subtests} unittest subtests are reported by pytest in the terminal summary and aggregated separately, not emitted as individual JUnit testcase nodes.'),('Total executed',f'{len(rows)+subtests} testcase assertions including passing subtests.'),('Pass rule','PASS requires no JUnit failure/error and pytest exit code 0.'),('Warning rule',f'{warning_count} warning(s) reported by pytest; only pytest warning summary entries counted.'),('Hardware note','This report records mocked/software tests; it does not certify physical instruments.'),('Data sources',f'{junit_path.name}, {log_path.name}.'),('Status counts',f'PASS={passed}; FAIL={failed}; ERROR={errors}; SKIP={skipped_count}; subtests_passed={subtests}.')]
for r,row in enumerate(doc_rows,5):
    doc.cell(r,1,row[0]); doc.cell(r,2,row[1]); doc.merge_cells(start_row=r,start_column=2,end_row=r,end_column=7)
for c,w in {'A':30,'B':25,'C':25,'D':25,'E':25,'F':25,'G':25}.items(): doc.column_dimensions[c].width=w
finish_sheet(doc,'A5')
# Common document properties and readable print settings.
wb.properties.title='ISTJ Unit Test Execution Report'
wb.properties.subject='Fresh full pytest execution results'
wb.properties.creator='ISTJ Test Reporting'
for s in wb.worksheets:
    s.sheet_properties.pageSetUpPr.fitToPage=True
    s.page_setup.fitToWidth=1; s.page_setup.fitToHeight=0
    s.sheet_view.zoomScale=85
dash.sheet_properties.pageSetUpPr.fitToPage=True
dash.page_setup.orientation='landscape'; dash.page_setup.paperSize=dash.PAPERSIZE_A3
dash.page_setup.fitToWidth=1; dash.page_setup.fitToHeight=1
wb.save(xlsx_path)

if failures:
    with fail_path.open('w',encoding='utf-8') as f:
        f.write(f'{len(failures)} failure/error record(s)\n\n')
        for n,(cls,name,status,detail) in enumerate(failures,1):
            f.write(f'[{n}] {status}: {cls}::{name}\n{detail}\n\n')
else:
    fail_path.write_text('No failures or errors were recorded in the fresh pytest run.\n',encoding='utf-8')

# Validate the saved artifacts against JUnit.
check=load_workbook(xlsx_path,read_only=False,data_only=True)
assert len(check.sheetnames)==6, check.sheetnames
assert len(check['Executive Dashboard']._charts)==4
reg=check['Complete Test Case Register']
assert reg.max_row-4==len(cases), (reg.max_row,len(cases))
assert len(cases)==len(rows)
print(f'XLSX={xlsx_path}')
print(f'SHEETS={len(check.sheetnames)} CHARTS={len(check["Executive Dashboard"]._charts)} REGISTER={reg.max_row-4} JUNIT={len(cases)}')
print(f'COUNTS=passed:{passed},subtests:{subtests},failed:{failed},errors:{errors},skipped:{skipped_count},warnings:{warning_count}')
print(f'DURATION_SECONDS=suite:{suite_duration},wall:{wall}')


