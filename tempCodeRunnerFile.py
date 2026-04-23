return render_template(
        'admin.html',
        products       = products,
        recent_orders  = recent_orders,
        categories     = categories,
        total_products = Product.query.count(),
        total_orders   = Order.query.count(),
        total_users    = User.query.count(),
        out_of_stock   = Product.query.filter(Product.stock <= 0).count(),  # ← add this
    )

@app.route('/admin/reports')
@login_required
@admin_required
def admin_reports():
    return render_template('admin_reports.html')
# ══════════════════════════════════════════════════════════
#  ADMIN — Product Management
# ══════════════════════════════════════════════════════════
@app.route('/admin/product/add', methods=['POST'])
@login_required