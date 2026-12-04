import csv, json, openpyxl
products=list(csv.DictReader(open('ozon_products_stock.csv',encoding='utf-8-sig',newline=''),delimiter=';'))
sheet=openpyxl.load_workbook('ozon_warehouse.xlsx',data_only=True).active
stock={r[1]:r[3] for r in list(sheet.values)[3:]}
jeans=[r for r in products if r['Тип']=='Джинсы']
assert len(jeans)==182 and len(stock)==33 and len({r['Артикул'] for r in jeans})==182
assert all(a in {r['Артикул'] for r in jeans} for a in stock)
rows=[['Джинсы (1020005038787720)',r['Артикул'],r['Название товара'],stock.get(r['Артикул'],0)+20] for r in jeans]
json.dump(rows,open('ozon_rows.json','w',encoding='utf-8'),ensure_ascii=False)
print('rows',len(rows),'previous stock positions',len(stock),'total added',20*len(rows))
