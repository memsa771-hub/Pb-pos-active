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

    # Current Open Day Inventory History
    open_day_end = timezone.now()
    last_end_day = EndDay.get_last_end_day()
    if last_end_day:
        open_day_start = last_end_day.end_date
    else:
        open_day_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)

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
    # Using strict inequalities (> date) mathematically guarantees that:
    # opening_qty of the next shift EXACTLY equals closed_qty of the current shift.
    
    # 1. Purchases After
    purchases_after_end = PurchaseItem.objects.filter(
        purchase__purchase_date__gt=end_date.date()
    ).values('inventory_item').annotate(total=Sum('quantity'))
    p_end_dict = {p['inventory_item']: p['total'] or Decimal('0') for p in purchases_after_end}
    
    purchases_after_start = PurchaseItem.objects.filter(
        purchase__purchase_date__gt=start_date.date()
    ).values('inventory_item').annotate(total=Sum('quantity'))
    p_start_dict = {p['inventory_item']: p['total'] or Decimal('0') for p in purchases_after_start}
    
    # 2. Adjustments After
    adj_after_end = StockAdjustment.objects.filter(
        date__gt=end_date
    ).values('inventory_item', 'action').annotate(total=Sum('quantity'))
    
    adj_after_start = StockAdjustment.objects.filter(
        date__gt=start_date
    ).values('inventory_item', 'action').annotate(total=Sum('quantity'))
    
    adj_add_end = {}
    adj_rm_end = {}
    for a in adj_after_end:
        if a['action'] == 'ADD': adj_add_end[a['inventory_item']] = a['total'] or Decimal('0')
        else: adj_rm_end[a['inventory_item']] = a['total'] or Decimal('0')
        
    adj_add_start = {}
    adj_rm_start = {}
    for a in adj_after_start:
        if a['action'] == 'ADD': adj_add_start[a['inventory_item']] = a['total'] or Decimal('0')
        else: adj_rm_start[a['inventory_item']] = a['total'] or Decimal('0')
        
    # 3. Usage After
    usage_after_end = OrderItem.objects.filter(
        order__order_status='Completed',
        order__created_at__gt=end_date,
        product__recipes__isnull=False
    ).values('product__recipes__ingredient').annotate(
        total_usage=Sum(F('quantity') * F('product__recipes__quantity_required'), output_field=DecimalField())
    )
    u_end_dict = {u['product__recipes__ingredient']: u['total_usage'] or Decimal('0') for u in usage_after_end}
    
    usage_after_start = OrderItem.objects.filter(
        order__order_status='Completed',
        order__created_at__gt=start_date,
        product__recipes__isnull=False
    ).values('product__recipes__ingredient').annotate(
        total_usage=Sum(F('quantity') * F('product__recipes__quantity_required'), output_field=DecimalField())
    )
    u_start_dict = {u['product__recipes__ingredient']: u['total_usage'] or Decimal('0') for u in usage_after_start}

    items = InventoryItem.objects.filter(is_active=True).order_by('name')
    data = []
    
    for item in items:
        i_id = item.id
        
        # Totals After End Date (For Closed Qty)
        additions_after_end = Decimal(p_end_dict.get(i_id, 0)) + Decimal(adj_add_end.get(i_id, 0))
        removals_after_end = Decimal(u_end_dict.get(i_id, 0)) + Decimal(adj_rm_end.get(i_id, 0))
        
        # Totals After Start Date (For Opening Qty)
        additions_after_start = Decimal(p_start_dict.get(i_id, 0)) + Decimal(adj_add_start.get(i_id, 0))
        removals_after_start = Decimal(u_start_dict.get(i_id, 0)) + Decimal(adj_rm_start.get(i_id, 0))
        
        # Guaranteed Mathematical Calculation
        closed_qty = item.current_stock - additions_after_end + removals_after_end
        opening_qty = item.current_stock - additions_after_start + removals_after_start
        
        # Differences give us the activities during the shift
        purchase_qty = additions_after_start - additions_after_end
        usage_qty = removals_after_start - removals_after_end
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
def print_inventory_history(request):
    start_date_str = request.GET.get('start')
    end_date_str = request.GET.get('end')
    
    try:
        from django.utils.dateparse import parse_datetime
        open_day_start = parse_datetime(start_date_str) if start_date_str else timezone.now()
        open_day_end = parse_datetime(end_date_str) if end_date_str else timezone.now()
        
        # fallback if format is different
        if not open_day_start and start_date_str:
            open_day_start = datetime.strptime(start_date_str, '%Y-%m-%d %H:%M:%S')
            open_day_start = timezone.make_aware(open_day_start)
        if not open_day_end and end_date_str:
            open_day_end = datetime.strptime(end_date_str, '%Y-%m-%d %H:%M:%S')
            open_day_end = timezone.make_aware(open_day_end)
            
    except Exception:
        open_day_start = timezone.now()
        open_day_end = timezone.now()

    history_data = get_inventory_history_data(open_day_start, open_day_end)
    
    context = {
        'history_data': history_data,
        'start_date': open_day_start,
        'end_date': open_day_end,
        'now': timezone.now(),
        'business_name': request.session.get('business_name', 'PB POS'),
    }
    return render(request, 'inventory/reports/history_print.html', context)

@login_required
@can_view_stock_required
def inventory_past_history(request):
    """Shows all past End Days for Inventory reporting."""
    past_end_days = EndDay.objects.all().order_by('-end_date')
    
    # Pagination? (Optional, but let's do a simple full list or just slice)
    # We will pass a calculated period_start for each EndDay
    
    end_days_data = []
    end_days_list = list(past_end_days)
    
    for i in range(len(end_days_list)):
        ed = end_days_list[i]
        period_end = ed.end_date
        
        if i + 1 < len(end_days_list):
            period_start = end_days_list[i+1].end_date
        else:
            # First day fallback
            period_start = period_end.replace(hour=0, minute=0, second=0, microsecond=0)
            
        end_days_data.append({
            'end_day': ed,
            'period_start': period_start,
            'period_end': period_end,
            'period_start_str': period_start.strftime('%Y-%m-%d %H:%M:%S'),
            'period_end_str': period_end.strftime('%Y-%m-%d %H:%M:%S'),
        })
        
    context = {
        'end_days_data': end_days_data,
    }
    return render(request, 'inventory/reports/past_history.html', context)
