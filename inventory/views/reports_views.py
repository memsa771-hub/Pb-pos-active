from django.shortcuts import render
from django.contrib.auth.decorators import login_required
from django.db.models import Sum, F, DecimalField
from django.db.models.functions import TruncDay
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from datetime import timedelta
import json
import io

from inventory.models import InventoryItem, Purchase, StockAdjustment, PurchaseItem
from posapp.models import OrderItem, EndDay
from posapp.datetime_utils import parse_local_datetime_param, local_date_range_bounds
from datetime import datetime, date
from decimal import Decimal
from posapp.decorators import can_view_stock_required

# Excel Export Setup (Optional Dependencies)
EXCEL_EXPORT_AVAILABLE = False
try:
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill
    from openpyxl.utils import get_column_letter
    EXCEL_EXPORT_AVAILABLE = True
except ImportError:
    pass

# ----------------- MAIN REPORTS DASHBOARD ----------------- #

@login_required
@can_view_stock_required
def reports_dashboard(request):
    """
    Shows High-Level Inventory Stats:
    - Total Asset Value (Current Stock * Cost)
    - Monthly Spending
    - Monthly Loss (Wastage)
    """
    
    # 1. Total Inventory Valuation (Assets)
    # Formula: Sum(Cost Price * Current Stock)
    stock_valuation = InventoryItem.objects.filter(is_active=True).aggregate(
        total_value=Sum(F('cost_price') * F('current_stock'), output_field=DecimalField())
    )['total_value'] or 0

    # 2. Monthly Purchase Stats (Current Month)
    today = timezone.now()
    first_day_month = today.replace(day=1, hour=0, minute=0, second=0)
    
    monthly_purchases = Purchase.objects.filter(
        purchase_date__gte=first_day_month
    ).aggregate(total=Sum('total_amount'))['total'] or 0

    # 3. Monthly Wastage Stats
    # Hum sirf 'Wastage' aur 'Theft' ko loss count krain gay
    monthly_wastage_items = StockAdjustment.objects.filter(
        date__gte=first_day_month,
        adjustment_type__in=['Wastage', 'Theft'],
        action='REMOVE'
    )
    
    # Calculate wastage value manually (Qty * Item Cost)
    monthly_wastage_value = sum(adj.quantity * adj.inventory_item.cost_price for adj in monthly_wastage_items)

    # 4. Low Stock Alerts Count
    low_stock_count = 0
    active_items = InventoryItem.objects.filter(is_active=True)
    for item in active_items:
        if item.current_stock <= item.min_stock_level:
            low_stock_count += 1

    # History table date filter
    history_range = request.GET.get('history_range', 'open_day')
    hist_start = request.GET.get('hist_start', '')
    hist_end = request.GET.get('hist_end', '')
    
    today_local = timezone.localtime(timezone.now()).date()
    open_day_end = timezone.now()
    
    if history_range == 'open_day':
        last_end_day = EndDay.get_last_end_day()
        if last_end_day:
            open_day_start = last_end_day.end_date
        else:
            open_day_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    elif history_range == 'last_day':
        # Last closed business day
        end_days = list(EndDay.objects.order_by('-end_date')[:2])
        if len(end_days) >= 1:
            open_day_end = end_days[0].end_date
            if len(end_days) >= 2:
                open_day_start = end_days[1].end_date
            else:
                open_day_start = open_day_end.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            # Fallback to chronological yesterday
            yesterday = today_local - timedelta(days=1)
            open_day_start, open_day_end = local_date_range_bounds(yesterday, yesterday)
    elif history_range == '7days':
        start_date_obj = today_local - timedelta(days=7)
        open_day_start, open_day_end = local_date_range_bounds(start_date_obj, today_local)
    elif history_range == '30days':
        start_date_obj = today_local - timedelta(days=30)
        open_day_start, open_day_end = local_date_range_bounds(start_date_obj, today_local)
    elif history_range == 'custom' and hist_start and hist_end:
        open_day_start = parse_local_datetime_param(hist_start)
        open_day_end = parse_local_datetime_param(hist_end, end_of_day_if_date_only=True)
    else:
        last_end_day = EndDay.get_last_end_day()
        open_day_start = last_end_day.end_date if last_end_day else timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)

    history_data = get_inventory_history_data(open_day_start, open_day_end)

    context = {
        'stock_valuation': stock_valuation,
        'monthly_purchases': monthly_purchases,
        'monthly_wastage_value': monthly_wastage_value,
        'low_stock_count': low_stock_count,
        'excel_export_available': EXCEL_EXPORT_AVAILABLE,
        'history_data': history_data,
        'open_day_start': open_day_start,
        'open_day_end': open_day_end,
        'history_range': history_range,
        'hist_start': hist_start,
        'hist_end': hist_end,
    }
    return render(request, 'inventory/reports/dashboard.html', context)


# ----------------- PURCHASE HISTORY (CHARTS) ----------------- #

@login_required
@can_view_stock_required
def purchase_report(request):
    """Shows Purchase History filtered by date with Chart Data"""
    
    # Date Filtering
    date_range = request.GET.get('range', '30days')
    today = timezone.now().date()
    
    if date_range == '7days':
        start_date = today - timedelta(days=7)
    elif date_range == '30days':
        start_date = today - timedelta(days=30)
    elif date_range == 'this_year':
        start_date = today.replace(month=1, day=1)
    else:
        start_date = today - timedelta(days=30)

    # Query Purchases
    purchases = Purchase.objects.filter(purchase_date__gte=start_date).order_by('purchase_date')

    # Chart Data Preparation (Group by Day)
    daily_data = purchases.values('purchase_date').annotate(
        total=Sum('total_amount')
    ).order_by('purchase_date')

    # Chart Labels
    chart_labels = [item['purchase_date'].strftime('%Y-%m-%d') for item in daily_data]
    chart_values = [float(item['total']) for item in daily_data]

    context = {
        'purchases': purchases,
        'chart_labels': json.dumps(chart_labels),
        'chart_values': json.dumps(chart_values),
        'date_range': date_range,
        'total_spent': sum(chart_values)
    }
    return render(request, 'inventory/reports/purchase_report.html', context)


# ----------------- EXCEL EXPORT (STOCK VALUATION) ----------------- #

@login_required
@can_view_stock_required
def export_inventory_excel(request):
    """Generates an Excel file of Current Inventory Status & Value"""
    
    if not EXCEL_EXPORT_AVAILABLE:
        return JsonResponse({'error': 'Excel dependencies (openpyxl) not installed on server.'}, status=400)

    try:
        # Fetch Active Items
        items = InventoryItem.objects.filter(is_active=True).select_related('category').order_by('category__name', 'name')
        
        # Setup Excel
        wb = Workbook()
        ws = wb.active
        ws.title = "Inventory Valuation"
        
        # Styling
        bold = Font(bold=True)
        header_fill = PatternFill(start_color="CCE5FF", end_color="CCE5FF", fill_type="solid")
        center = Alignment(horizontal="center", vertical="center")
        
        # Report Header
        ws.merge_cells('A1:E1')
        ws['A1'] = f"Inventory Valuation Report - {timezone.now().strftime('%d %b %Y')}"
        ws['A1'].font = Font(size=14, bold=True)
        ws['A1'].alignment = center
        
        # Table Columns
        headers = ['Category', 'Item Name', 'Current Stock', 'Cost Price (Per Unit)', 'Total Asset Value']
        ws.append([]) # Blank row for spacing
        ws.append(headers)
        
        # Style Headers
        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=3, column=col_num)
            cell.font = bold
            cell.fill = header_fill
            ws.column_dimensions[get_column_letter(col_num)].width = 22

        # Fill Data Rows
        grand_total_value = 0
        
        for item in items:
            total_val = item.current_stock * item.cost_price
            grand_total_value += total_val
            
            ws.append([
                item.category.name if item.category else "Uncategorized",
                item.name,
                f"{item.current_stock} {item.unit}",
                float(item.cost_price),
                float(total_val)
            ])
            
        # Grand Total Row at Bottom
        total_row = ws.max_row + 2
        ws.cell(row=total_row, column=4, value="GRAND TOTAL ASSETS:").font = bold
        ws.cell(row=total_row, column=5, value=float(grand_total_value)).font = bold
        
        # Save to Memory buffer
        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        
        # Create HTTP Response
        filename = f"Inventory_Valuation_{timezone.now().strftime('%Y%m%d')}.xlsx"
        response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        return response

    except Exception as e:
        return JsonResponse({'error': f'Export failed: {str(e)}'}, status=500)

# ----------------- INVENTORY HISTORY REPORT ----------------- #

def get_inventory_history_data(start_date, end_date):
    # Aggregations using ORM for efficiency
    
    # 1. After end_date
    purchases_after = PurchaseItem.objects.filter(
        purchase__purchase_date__gt=end_date.date()
    ).values('inventory_item').annotate(total=Sum('quantity'))
    purchases_after_dict = {p['inventory_item']: p['total'] or Decimal('0') for p in purchases_after}
    
    # 2. During period
    purchases_during = PurchaseItem.objects.filter(
        purchase__purchase_date__gte=start_date.date(),
        purchase__purchase_date__lte=end_date.date()
    ).values('inventory_item').annotate(total=Sum('quantity'))
    purchases_during_dict = {p['inventory_item']: p['total'] or Decimal('0') for p in purchases_during}
    
    # Adjustments
    adj_after = StockAdjustment.objects.filter(
        date__gt=end_date
    ).values('inventory_item', 'action').annotate(total=Sum('quantity'))
    
    adj_during = StockAdjustment.objects.filter(
        date__gte=start_date,
        date__lte=end_date
    ).values('inventory_item', 'action').annotate(total=Sum('quantity'))
    
    adj_add_after = {}
    adj_rm_after = {}
    for a in adj_after:
        if a['action'] == 'ADD': adj_add_after[a['inventory_item']] = a['total'] or Decimal('0')
        else: adj_rm_after[a['inventory_item']] = a['total'] or Decimal('0')
        
    adj_add_during = {}
    adj_rm_during = {}
    for a in adj_during:
        if a['action'] == 'ADD': adj_add_during[a['inventory_item']] = a['total'] or Decimal('0')
        else: adj_rm_during[a['inventory_item']] = a['total'] or Decimal('0')
        
    # Sales Usage
    usage_after = OrderItem.objects.filter(
        order__order_status='Completed',
        order__created_at__gt=end_date,
        product__recipes__isnull=False
    ).values('product__recipes__ingredient').annotate(
        total_usage=Sum(F('quantity') * F('product__recipes__quantity_required'), output_field=DecimalField())
    )
    usage_after_dict = {u['product__recipes__ingredient']: u['total_usage'] or Decimal('0') for u in usage_after}
    
    usage_during = OrderItem.objects.filter(
        order__order_status='Completed',
        order__created_at__gte=start_date,
        order__created_at__lte=end_date,
        product__recipes__isnull=False
    ).values('product__recipes__ingredient').annotate(
        total_usage=Sum(F('quantity') * F('product__recipes__quantity_required'), output_field=DecimalField())
    )
    usage_during_dict = {u['product__recipes__ingredient']: u['total_usage'] or Decimal('0') for u in usage_during}

    items = InventoryItem.objects.filter(is_active=True).order_by('name')
    data = []
    
    for item in items:
        i_id = item.id
        
        # After Period Additions/Removals
        p_after = Decimal(purchases_after_dict.get(i_id, 0))
        a_add_after = Decimal(adj_add_after.get(i_id, 0))
        a_rm_after = Decimal(adj_rm_after.get(i_id, 0))
        u_after = Decimal(usage_after_dict.get(i_id, 0))
        
        additions_after = p_after + a_add_after
        removals_after = u_after + a_rm_after
        
        # During Period Additions/Removals
        p_during = Decimal(purchases_during_dict.get(i_id, 0))
        a_add_during = Decimal(adj_add_during.get(i_id, 0))
        a_rm_during = Decimal(adj_rm_during.get(i_id, 0))
        u_during = Decimal(usage_during_dict.get(i_id, 0))
        
        additions_during = p_during + a_add_during
        removals_during = u_during + a_rm_during
        
        # Backwards Calculation
        closed_qty = item.current_stock - additions_after + removals_after
        opening_qty = closed_qty - additions_during + removals_during
        
        purchase_qty = additions_during
        usage_qty = removals_during
        total_qty = opening_qty + purchase_qty
        
        data.append({
            'sr': len(data) + 1,
            'name': item.name,
            'unit': item.unit,
            'opening': opening_qty,
            'purchase': purchase_qty,
            'total': total_qty,
            'usage': usage_qty,
            'closed': closed_qty,
        })
        
    return data

@login_required
@can_view_stock_required
def export_inventory_history_excel(request):
    if not EXCEL_EXPORT_AVAILABLE:
        return JsonResponse({'error': 'Excel dependencies not installed.'}, status=400)
        
    start_date = request.GET.get('start')
    end_date = request.GET.get('end')
    
    try:
        today_local = timezone.localtime(timezone.now()).date()
        if start_date and end_date:
            range_start = parse_local_datetime_param(start_date)
            range_end = parse_local_datetime_param(end_date, end_of_day_if_date_only=True)
            start_date_obj = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date_obj = datetime.strptime(end_date, '%Y-%m-%d').date()
        else:
            start_date_obj = today_local - timedelta(days=30)
            end_date_obj = today_local
            range_start, range_end = local_date_range_bounds(start_date_obj, end_date_obj)

        data = get_inventory_history_data(range_start, range_end)
        
        wb = Workbook()
        ws = wb.active
        ws.title = "Inventory History"
        
        bold = Font(bold=True)
        header_fill = PatternFill(start_color="CCE5FF", end_color="CCE5FF", fill_type="solid")
        center = Alignment(horizontal="center", vertical="center")
        
        ws.merge_cells('A1:G1')
        ws['A1'] = f"Inventory History Report ({start_date_obj.strftime('%d %b %Y')} - {end_date_obj.strftime('%d %b %Y')})"
        ws['A1'].font = Font(size=14, bold=True)
        ws['A1'].alignment = center
        
        headers = ['SR', 'Name', 'Opening', 'Purchase', 'Total', 'Usage', 'Closed']
        ws.append([])
        ws.append(headers)
        
        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=3, column=col_num)
            cell.font = bold
            cell.fill = header_fill
            ws.column_dimensions[get_column_letter(col_num)].width = 15
        
        ws.column_dimensions['B'].width = 25
        
        for row in data:
            ws.append([
                row['sr'],
                row['name'],
                f"{float(row['opening']):.2f} {row['unit']}",
                f"{float(row['purchase']):.2f} {row['unit']}",
                f"{float(row['total']):.2f} {row['unit']}",
                f"{float(row['usage']):.2f} {row['unit']}",
                f"{float(row['closed']):.2f} {row['unit']}",
            ])
            
        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        
        filename = f"Inventory_History_{start_date_obj.strftime('%Y%m%d')}_{end_date_obj.strftime('%Y%m%d')}.xlsx"
        response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        return response
        
    except Exception as e:
        return JsonResponse({'error': f'Export failed: {str(e)}'}, status=500)
