import csv
import html
import io

COLUMNS = [('title','商品'),('category','品类'),('visual_score','视觉分'),('price_low','最低价'),
           ('selection_status','选款状态'),('sourcing_status','货源状态'),('purchase_ready','可采购'),
           ('selection_reason','判定原因'),('availability_observed_at','证据时间'),('product_url','参考链接')]


def safe_cell(value):
    text = '' if value is None else str(value)
    if text.lstrip().startswith(('=','+','-','@')) or text.startswith(('\t','\r','\n')):
        return "'"+text
    return text


def export_csv(rows):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow([title for _,title in COLUMNS])
    for row in rows:
        writer.writerow([safe_cell(row.get(key)) for key,_ in COLUMNS])
    return '\ufeff'+stream.getvalue()


def export_markdown(rows):
    def cell(v):
        return html.escape('' if v is None else str(v)).replace('|','\\|').replace('\n',' ').replace('\r',' ')
    lines = ['# 选品复核结果','','结果仅供复核；视觉评分不代表实物质量，可采购须另行核验。','',
             '| '+' | '.join(title for _,title in COLUMNS)+' |','| '+' | '.join('---' for _ in COLUMNS)+' |']
    lines += ['| '+' | '.join(cell(row.get(k)) for k,_ in COLUMNS)+' |' for row in rows]
    return '\n'.join(lines)

