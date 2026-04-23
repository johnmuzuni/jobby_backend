from dotenv import load_dotenv
load_dotenv()   # ← must be before os.environ.get() calls
from flask import Flask, render_template, request, redirect, url_for, flash, abort, jsonify, session
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from flask_mail import Mail, Message
from datetime import datetime, timedelta, timezone
from functools import wraps
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import inspect, text
import atexit, os, random

try:
    import africastalking
    AFRICASTALKING_AVAILABLE = True
except ImportError:
    AFRICASTALKING_AVAILABLE = False

# ══════════════════════════════════════════════════════════
#  APP CONFIGURATION
# ══════════════════════════════════════════════════════════
app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'jobby-unique-store-secret-key-change-in-production')

_db_url = os.environ.get('DATABASE_URL') or 'sqlite:///shopease.db'
if _db_url.startswith('postgres://'):
    _db_url = _db_url.replace('postgres://', 'postgresql://', 1)
app.config['SQLALCHEMY_DATABASE_URI']      = _db_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# Flask-Mail (Gmail SMTP)
app.config['MAIL_SERVER']         = 'smtp.gmail.com'
app.config['MAIL_PORT']           = 587
app.config['MAIL_USE_TLS']        = True
app.config['MAIL_USERNAME']       = os.environ.get('MAIL_USERNAME')
app.config['MAIL_PASSWORD']       = os.environ.get('MAIL_PASSWORD')
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get('MAIL_USERNAME', 'muzunijohn2@gmail.com')

mail         = Mail(app)
db           = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view             = 'login'
login_manager.login_message          = 'Please log in to continue.'
login_manager.login_message_category = 'warning'


# ══════════════════════════════════════════════════════════
#  MODELS
# ══════════════════════════════════════════════════════════
class User(db.Model, UserMixin):
    id              = db.Column(db.Integer,     primary_key=True)
    username        = db.Column(db.String(150), unique=True, nullable=False)
    email           = db.Column(db.String(200), unique=True, nullable=True)
    password        = db.Column(db.String(256), nullable=False)
    is_admin        = db.Column(db.Boolean,     default=False)
    is_active_acct  = db.Column(db.Boolean,     default=True)   # admin can deactivate
    created_at      = db.Column(db.DateTime,    default=lambda: datetime.now(timezone.utc))
    phone           = db.Column(db.String(20))
    two_fa_enabled  = db.Column(db.Boolean,     default=False)
    two_fa_method   = db.Column(db.String(10),  default='email')  # 'email' or 'sms'
    otp_code        = db.Column(db.String(6))
    otp_expiry      = db.Column(db.DateTime)
    failed_logins   = db.Column(db.Integer,     default=0)
    locked_until    = db.Column(db.DateTime)
    last_login      = db.Column(db.DateTime)
    orders          = db.relationship('Order', backref='user', lazy=True)

    @app.context_processor
    def inject_globals():
        cart_count = 0
        wishlist_count = 0
        if current_user.is_authenticated:
            cart_count = CartItem.query.filter_by(user_id=current_user.id).count()
            wishlist_count = Wishlist.query.filter_by(user_id=current_user.id).count()
        return dict(
            cart_count=cart_count,
            wishlist_count=wishlist_count,
            to_ugx=to_ugx
           
        )

    # Flask-Login requires get_id + is_active
    def get_id(self):
        return str(self.id)

    @property
    def is_active(self):
        return self.is_active_acct

    def is_locked(self):
        if self.locked_until:
            lu = self.locked_until
            if lu.tzinfo is None:
                lu = lu.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) < lu
        return False

    def record_failed_login(self):
        self.failed_logins = (self.failed_logins or 0) + 1
        if self.failed_logins >= 5:
            self.locked_until  = datetime.now(timezone.utc) + timedelta(minutes=30)
            self.failed_logins = 0
        db.session.commit()

    def reset_failed_logins(self):
        self.failed_logins = 0
        self.locked_until  = None
        db.session.commit()
    
    def is_low_stock(self):
         return 0 < self.stock <= 5

class Product(db.Model):
    id          = db.Column(db.Integer,     primary_key=True)
    name        = db.Column(db.String(100), nullable=False)
    price       = db.Column(db.Float,       nullable=False)
    description = db.Column(db.Text)
    category    = db.Column(db.String(50),  nullable=False, default='General')
    stock       = db.Column(db.Integer,     default=0)
    images      = db.Column(db.JSON,        default=list)
    created_at  = db.Column(db.DateTime,    default=lambda: datetime.now(timezone.utc))
    reviews    = db.relationship('Review', backref='product', lazy=True)

    def is_out_of_stock(self):
        return self.stock <= 0

    def is_low_stock(self):
        return 0 < self.stock <= 5
    
    def avg_rating(self):
        if not self.reviews:
            return 0
        return round(sum(r.rating for r in self.reviews) / len(self.reviews), 1)
    
    def avg_rating(self):
        return 0
    
class Review(db.Model):
    id         = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    user_id    = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    rating     = db.Column(db.Integer, nullable=False)
    comment    = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))   
    user       = db.relationship('User', backref='reviews') 
    
class CartItem(db.Model):
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('user.id'),    nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    quantity   = db.Column(db.Integer, default=1)
    product    = db.relationship('Product')


class Order(db.Model):
    id                = db.Column(db.Integer,    primary_key=True)
    user_id           = db.Column(db.Integer,    db.ForeignKey('user.id'), nullable=False)
    order_date        = db.Column(db.DateTime,   default=lambda: datetime.now(timezone.utc))
    total             = db.Column(db.Float,      nullable=False)
    status            = db.Column(db.String(20), default='Pending')
    payment_method    = db.Column(db.String(30), default='Cash on Delivery')
    payment_status    = db.Column(db.String(20), default='Pending')   # ← add this
    phone_number      = db.Column(db.String(15))
    notification_sent = db.Column(db.Boolean,    default=False)
    delivery_address  = db.Column(db.String(500))
    delivery_area     = db.Column(db.String(200))
    delivery_landmark = db.Column(db.String(200))
    delivery_lat      = db.Column(db.Float)
    delivery_lng      = db.Column(db.Float)
    items             = db.relationship('OrderItem', backref='order', cascade='all, delete-orphan')


class OrderItem(db.Model):
    id         = db.Column(db.Integer, primary_key=True)
    order_id   = db.Column(db.Integer, db.ForeignKey('order.id'),   nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    quantity   = db.Column(db.Integer, nullable=False)
    price      = db.Column(db.Float,   nullable=False)
    product    = db.relationship('Product')


class StoreSettings(db.Model):
    id              = db.Column(db.Integer,     primary_key=True)
    order_email     = db.Column(db.String(200), default='muzunijohn2@gmail.com')
    whatsapp_number = db.Column(db.String(20),  default='256789729212')
    store_name      = db.Column(db.String(100), default='Jobby Unique Store')
    currency        = db.Column(db.String(10),  default='UGX')
    usd_to_ugx_rate = db.Column(db.Float,       default=3700.0)
    sms_api_key     = db.Column(db.String(200))
    sms_username    = db.Column(db.String(100), default='sandbox')
    sms_sender_id   = db.Column(db.String(20),  default='JOBBYSTORE')


# ══════════════════════════════════════════════════════════
#  DB MIGRATION
# ══════════════════════════════════════════════════════════
def upgrade_db():
    inspector = inspect(db.engine)

    def add_col(table, col_def):
        try:
            existing = [c['name'] for c in inspector.get_columns(table)]
            col_name = col_def.split()[0]
            if col_name not in existing:
                with db.engine.connect() as conn:
                    conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {col_def}'))
                    conn.commit()
        except Exception as e:
            print(f'[DB Upgrade] {table}.{col_def}: {e}')

    add_col('user', 'phone VARCHAR(20)')
    add_col('user', 'two_fa_enabled BOOLEAN DEFAULT 0')
    add_col('user', 'two_fa_method VARCHAR(10) DEFAULT "email"')
    add_col('user', 'otp_code VARCHAR(6)')
    add_col('user', 'otp_expiry DATETIME')
    add_col('user', 'is_active_acct BOOLEAN DEFAULT 1')
    add_col('user', 'failed_logins INTEGER DEFAULT 0')
    add_col('user', 'locked_until DATETIME')
    add_col('user', 'last_login DATETIME')

    add_col('order', 'delivery_address VARCHAR(500)')
    add_col('order', 'delivery_area VARCHAR(200)')
    add_col('order', 'delivery_landmark VARCHAR(200)')
    add_col('order', 'delivery_lat FLOAT')
    add_col('order', 'delivery_lng FLOAT')

    add_col('store_settings', 'sms_api_key VARCHAR(200)')
    add_col('store_settings', "sms_username VARCHAR(100) DEFAULT 'sandbox'")
    add_col('store_settings', "sms_sender_id VARCHAR(20) DEFAULT 'JOBBYSTORE'")


# ══════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════
@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def to_ugx(usd_price):
    settings = StoreSettings.query.first()
    rate = settings.usd_to_ugx_rate if settings else 3700
    return int(usd_price * rate)


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            abort(403)
        return f(*args, **kwargs)
    return decorated

def generate_otp():
    return str(random.randint(100000, 999999))


def send_otp_email(user, otp):
    """Send OTP code via email."""
    try:
        msg = Message(
            subject    = 'Your Jobby Unique Store Login Code',
            recipients = [user.email]
        )
        msg.body = (
            f"Hi {user.username},\n\n"
            f"Your one-time login code is:\n\n"
            f"  {otp}\n\n"
            f"This code expires in 10 minutes. Do not share it with anyone.\n\n"
            f"If you did not request this, please ignore this email.\n\n"
            f"— Jobby Unique Store"
        )
        msg.html = f"""
        <div style="font-family:Arial,sans-serif;max-width:480px;margin:0 auto;padding:32px;background:#f9f9f9;">
          <div style="background:#0A1628;padding:24px;border-radius:12px 12px 0 0;text-align:center;">
            <h2 style="color:#fff;margin:0;font-size:1.4rem;">JOBBY <span style="color:#FFC107;">UNIQUE STORE</span></h2>
          </div>
          <div style="background:#fff;padding:32px;border-radius:0 0 12px 12px;border:1px solid #e0e0e0;border-top:none;">
            <p style="color:#333;margin-bottom:8px;">Hi <strong>{user.username}</strong>,</p>
            <p style="color:#555;margin-bottom:24px;">Use the code below to complete your login:</p>
            <div style="background:#EEF2FF;border:2px dashed #1565C0;border-radius:10px;padding:20px;text-align:center;margin-bottom:24px;">
              <span style="font-size:2.2rem;font-weight:900;letter-spacing:10px;color:#1565C0;font-family:monospace;">{otp}</span>
            </div>
            <p style="color:#888;font-size:.85rem;margin-bottom:4px;">⏱ Valid for <strong>10 minutes</strong></p>
            <p style="color:#888;font-size:.85rem;">🔒 Never share this code with anyone.</p>
          </div>
        </div>"""
        mail.send(msg)
        return True
    except Exception as e:
        print(f'[OTP Email Error] {e}')
        return False


def send_sms(phone, message):
    settings = StoreSettings.query.first()
    api_key  = settings.sms_api_key   if settings else None
    username = settings.sms_username  if settings else 'sandbox'
    sender   = settings.sms_sender_id if settings else 'JOBBYSTORE'
    if AFRICASTALKING_AVAILABLE and api_key:
        try:
            africastalking.initialize(username, api_key)
            sms = africastalking.SMS
            if not phone.startswith('+'):
                phone = '+' + phone.lstrip('0')
            sms.send(message, [phone], sender)
            print(f'[SMS] Sent to {phone}')
            return True
        except Exception as e:
            print(f'[SMS Error] {e}')
    else:
        print(f'[SMS DEV] To {phone}: {message}')
    return False


def send_notification_email(subject, recipients, body):
    """Generic email for order notifications."""
    try:
        msg = Message(subject=subject, recipients=recipients)
        msg.body = body
        mail.send(msg)
        return True
    except Exception as e:
        print(f'[Mail Error] {e}')
        return False


# ══════════════════════════════════════════════════════════
#  BATCH NOTIFICATION SCHEDULER
# ══════════════════════════════════════════════════════════
def send_batch_notifications():
    with app.app_context():
        one_min_ago    = datetime.now(timezone.utc) - timedelta(minutes=1)
        pending_orders = Order.query.filter(
            Order.notification_sent == False,
            Order.order_date        <= one_min_ago
        ).all()
        if not pending_orders:
            return

        settings     = StoreSettings.query.first()
        admin_email  = settings.order_email     if settings else 'muzunijohn2@gmail.com'
        whatsapp_num = settings.whatsapp_number if settings else ''

        for order in pending_orders:
            try:
                items_summary = '\n'.join(
                    f'  • {i.product.name} x{i.quantity} = UGX {to_ugx(i.price * i.quantity):,}'
                    for i in order.items
                )
                send_notification_email(
                    subject    = f'New Order #{order.id} — Jobby Unique Store',
                    recipients = [admin_email],
                    body       = (
                        f"New Order Received!\n\nOrder: #{order.id}\n"
                        f"Customer: {order.user.username}\n"
                        f"Total: UGX {to_ugx(order.total):,}\n"
                        f"Payment: {order.payment_method}\n"
                        f"Phone: {order.phone_number or 'N/A'}\n"
                        f"Delivery: {order.delivery_address or 'N/A'}\n"
                        f"Items:\n{items_summary}"
                    )
                )
                if order.user.email:
                    send_notification_email(
                        subject    = f'Order #{order.id} Confirmed — Jobby Unique Store',
                        recipients = [order.user.email],
                        body       = (
                            f"Dear {order.user.username},\n\n"
                            f"Order #{order.id} confirmed!\n"
                            f"Total: UGX {to_ugx(order.total):,}\n"
                            f"Payment: {order.payment_method}\n"
                            f"Delivery: {order.delivery_address or 'To be confirmed'}\n"
                            f"WhatsApp: +{whatsapp_num}\n"
                            f"Track: /track-order/{order.id}\n\n"
                            f"Thank you for shopping with Jobby Unique Store!"
                        )
                    )
                if order.user.phone:
                    send_sms(
                        order.user.phone,
                        f"Jobby Unique Store: Order #{order.id} confirmed! "
                        f"Total: UGX {to_ugx(order.total):,}. We'll contact you soon!"
                    )
                order.notification_sent = True
            except Exception as e:
                print(f'[Notification Error] Order #{order.id}: {e}')
        db.session.commit()


scheduler = BackgroundScheduler()
scheduler.add_job(send_batch_notifications, 'interval', minutes=1)
scheduler.start()
atexit.register(lambda: scheduler.shutdown(wait=False))


# ══════════════════════════════════════════════════════════
#  AUTH ROUTES
# ══════════════════════════════════════════════════════════
@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        email    = request.form.get('email', '').strip()
        phone    = request.form.get('phone', '').strip()
        password = request.form.get('password', '')

        if not username or not password:
            flash('Username and password are required.', 'danger')
            return redirect(url_for('register'))
        if len(password) < 6:
            flash('Password must be at least 6 characters.', 'danger')
            return redirect(url_for('register'))
        if User.query.filter_by(username=username).first():
            flash('Username already taken.', 'danger')
            return redirect(url_for('register'))
        if email and User.query.filter_by(email=email).first():
            flash('Email already registered.', 'danger')
            return redirect(url_for('register'))

        user = User(
            username = username,
            email    = email or None,
            phone    = phone or None,
            password = generate_password_hash(password),
        )
        db.session.add(user)
        db.session.commit()
        flash('Account created! Please log in.', 'success')
        return redirect(url_for('login'))

    return render_template('register.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        user     = User.query.filter_by(username=username).first()

        if not user:
            flash('Invalid username or password.', 'danger')
            return render_template('login.html')

        # Check account active
        if not user.is_active_acct:
            flash('Your account has been deactivated. Please contact support.', 'danger')
            return render_template('login.html')

        # Check lockout
        if user.is_locked():
            flash('Account temporarily locked after too many failed attempts. Try again in 30 minutes.', 'danger')
            return render_template('login.html')

        if check_password_hash(user.password, password):
            user.reset_failed_logins()
            user.last_login = datetime.now(timezone.utc)
            db.session.commit()

            # 2FA required?
            if user.two_fa_enabled:
                otp = generate_otp()
                session['2fa_user_id'] = user.id
                session['2fa_otp']     = otp
                session['2fa_expiry']  = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()

                method = user.two_fa_method or 'email'

                if method == 'sms' and user.phone:
                    sent = send_sms(user.phone, f'Jobby Unique Store: Your login OTP is {otp}. Valid 10 minutes.')
                    if sent:
                        flash(f'OTP sent via SMS to ...{user.phone[-4:]}', 'info')
                    else:
                        flash(f'[DEV] SMS OTP: {otp}', 'warning')
                else:
                    # Default: send via email
                    if user.email:
                        sent = send_otp_email(user, otp)
                        if sent:
                            flash(f'OTP sent to {user.email[:3]}***{user.email.split("@")[1]}', 'info')
                        else:
                            flash(f'[DEV] Email OTP: {otp} (email not configured)', 'warning')
                    else:
                        flash(f'[DEV] OTP: {otp} (no email set — add one in your profile)', 'warning')

                return redirect(url_for('verify_otp'))

            login_user(user)
            flash(f'Welcome back, {user.username}!', 'success')
            next_page = request.args.get('next')
            return redirect(next_page or url_for('index'))
        else:
            user.record_failed_login()
            remaining = max(0, 5 - (user.failed_logins or 0))
            flash(f'Invalid password. {remaining} attempt(s) left before lockout.', 'danger')

    return render_template('login.html')

@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        email = request.form.get('email')
        user = User.query.filter_by(email=email).first()
        if user:
            # your reset logic here (e.g. send email/SMS OTP)
            flash('Password reset instructions sent.', 'success')
        else:
            flash('No account found with that email.', 'danger')
        return redirect(url_for('forgot_password'))
    return render_template('forgot_password.html')

@app.route('/verify-otp', methods=['GET', 'POST'])
def verify_otp():
    user_id = session.get('2fa_user_id')
    if not user_id:
        return redirect(url_for('login'))

    if request.method == 'POST':
        entered_otp = request.form.get('otp', '').strip()
        stored_otp  = session.get('2fa_otp')
        expiry_str  = session.get('2fa_expiry')

        if expiry_str:
            expiry = datetime.fromisoformat(expiry_str)
            if datetime.now(timezone.utc) > expiry:
                for k in ('2fa_user_id', '2fa_otp', '2fa_expiry'):
                    session.pop(k, None)
                flash('OTP expired. Please log in again.', 'danger')
                return redirect(url_for('login'))

        if entered_otp == stored_otp:
            user = db.session.get(User, user_id)
            for k in ('2fa_user_id', '2fa_otp', '2fa_expiry'):
                session.pop(k, None)
            login_user(user)
            flash(f'Welcome back, {user.username}!', 'success')
            return redirect(url_for('index'))
        else:
            flash('Invalid OTP. Please try again.', 'danger')

    user = db.session.get(User, user_id)
    method = (user.two_fa_method or 'email') if user else 'email'
    return render_template('verify_otp.html', method=method, user=user)


@app.route('/resend-otp')
def resend_otp():
    user_id = session.get('2fa_user_id')
    if not user_id:
        return redirect(url_for('login'))
    user = db.session.get(User, user_id)
    if user:
        otp = generate_otp()
        session['2fa_otp']    = otp
        session['2fa_expiry'] = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        method = user.two_fa_method or 'email'
        if method == 'sms' and user.phone:
            sent = send_sms(user.phone, f'Jobby Unique Store: Your new OTP is {otp}. Valid 10 minutes.')
            flash('New OTP sent via SMS.' if sent else f'[DEV] SMS OTP: {otp}', 'info' if sent else 'warning')
        else:
            sent = send_otp_email(user, otp) if user.email else False
            flash('New OTP sent to your email.' if sent else f'[DEV] Email OTP: {otp}', 'info' if sent else 'warning')
    return redirect(url_for('verify_otp'))


@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('You have been logged out.', 'info')
    return redirect(url_for('index'))


# ══════════════════════════════════════════════════════════
#  PROFILE & 2FA SETTINGS
# ══════════════════════════════════════════════════════════
@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    if request.method == 'POST':
        action = request.form.get('action')

        if action == 'update_profile':
            phone = request.form.get('phone', '').strip()
            email = request.form.get('email', '').strip()
            current_user.phone = phone or None
            if email and email != current_user.email:
                if User.query.filter_by(email=email).first():
                    flash('Email already in use.', 'danger')
                    return redirect(url_for('profile'))
                current_user.email = email
            db.session.commit()
            flash('Profile updated successfully.', 'success')

        elif action == 'toggle_2fa':
            method = request.form.get('two_fa_method', 'email')
            if method == 'sms' and not current_user.phone:
                flash('Add a phone number first to use SMS 2FA.', 'warning')
            elif method == 'email' and not current_user.email:
                flash('Add an email address first to use Email 2FA.', 'warning')
            else:
                current_user.two_fa_enabled = not current_user.two_fa_enabled
                current_user.two_fa_method  = method
                db.session.commit()
                state = 'enabled' if current_user.two_fa_enabled else 'disabled'
                flash(f'2FA {state} via {method.upper()}.', 'success')

        elif action == 'change_password':
            old_pw  = request.form.get('old_password', '')
            new_pw  = request.form.get('new_password', '')
            conf_pw = request.form.get('confirm_password', '')
            if not check_password_hash(current_user.password, old_pw):
                flash('Current password is incorrect.', 'danger')
            elif new_pw != conf_pw:
                flash('New passwords do not match.', 'danger')
            elif len(new_pw) < 6:
                flash('Password must be at least 6 characters.', 'danger')
            else:
                current_user.password = generate_password_hash(new_pw)
                db.session.commit()
                flash('Password changed successfully.', 'success')

        return redirect(url_for('profile'))

    orders = Order.query.filter_by(user_id=current_user.id).order_by(Order.order_date.desc()).limit(5).all()
    return render_template('profile.html', orders=orders)


# ══════════════════════════════════════════════════════════
#  SHOP ROUTES
# ══════════════════════════════════════════════════════════
@app.route('/')
def index():
    selected_category = request.args.get('category', '').strip()
    search_query      = request.args.get('q', '').strip()

    query = Product.query
    if selected_category:
        query = query.filter_by(category=selected_category)
    if search_query:
        query = query.filter(db.or_(
            Product.name.ilike(f'%{search_query}%'),
            Product.description.ilike(f'%{search_query}%'),
            Product.category.ilike(f'%{search_query}%'),
        ))

    products   = query.order_by(Product.created_at.desc()).all()
    categories = [c[0] for c in db.session.query(Product.category).distinct().all()]

    return render_template(
        'index.html',
        products          = products,
        categories        = categories,
        selected_category = selected_category,
        search_query      = search_query,
        pagination        = None,
    )


@app.route('/product_detail/<int:product_id>')
def product_detail_json(product_id):
    product = db.session.get(Product, product_id)
    if not product:
        return jsonify({'error': 'Product not found'}), 404
    return jsonify({
        'id':          product.id,
        'name':        product.name,
        'price':       product.price,
        'description': product.description or 'No description available.',
        'category':    product.category,
        'images':      product.images if isinstance(product.images, list) else [],
    })

#review submission is also handled in this route for simplicity, but you can separate it if you prefer
@app.route('/product/<int:product_id>', methods=['GET', 'POST'])
@login_required
def product_detail(product_id):
    product = db.session.get(Product, product_id)
    if not product:
        abort(404)

    # Handle review submission
    if request.method == 'POST':
        rating  = int(request.form.get('rating', 5))
        comment = request.form.get('comment', '').strip()

        # Check if user already reviewed this product
        existing = Review.query.filter_by(
            user_id=current_user.id,
            product_id=product_id
        ).first()

        if existing:
            flash('You have already reviewed this product.', 'warning')
        elif not comment:
            flash('Please write a comment with your review.', 'warning')
        else:
            review = Review(
                product_id = product_id,
                user_id    = current_user.id,
                rating     = rating,
                comment    = comment
            )
            db.session.add(review)
            db.session.commit()
            flash('Review submitted successfully!', 'success')

        return redirect(url_for('product_detail', product_id=product_id))

    reviews = Review.query.filter_by(product_id=product_id).order_by(Review.created_at.desc()).all()
    return render_template('product_detail.html', product=product, reviews=reviews)

@app.route('/chatbot/search')
def chatbot_search():
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify({'products': [], 'message': 'Please enter a search term.'})
    results = Product.query.filter(db.or_(
        Product.name.ilike(f'%{q}%'),
        Product.description.ilike(f'%{q}%'),
        Product.category.ilike(f'%{q}%'),
    )).limit(5).all()
    products = [{'id': p.id, 'name': p.name, 'price': to_ugx(p.price), 'category': p.category, 'image': p.images[0] if p.images else '', 'in_stock': p.stock > 0} for p in results]
    message = f'Found {len(products)} product(s) for "{q}".' if products else f'No products found for "{q}".'
    return jsonify({'products': products, 'message': message})


@app.route('/search/image', methods=['POST'])
def image_search():
    import re
    if 'image' not in request.files:
        return jsonify({'redirect': url_for('index')})
    f = request.files['image']
    if not f.filename:
        return jsonify({'redirect': url_for('index')})
    name_only = os.path.splitext(f.filename)[0]
    keywords  = re.split(r'[\s_\-]+', name_only)
    keywords  = [k for k in keywords if len(k) > 2]
    query     = ' '.join(keywords[:3])
    return jsonify({'redirect': url_for('index', q=query) if query else url_for('index'), 'query': query})

# Wishlist model (add near your other models)
class Wishlist(db.Model):
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey('product.id'), nullable=False)
    product    = db.relationship('Product', backref='wishlisted_by')


# Wishlist page route
@app.route('/wishlist')
@login_required
def wishlist():
    items = Wishlist.query.filter_by(user_id=current_user.id).all()
    return render_template('wishlist.html', items=items)


# Toggle (add/remove) wishlist item — GET because template uses <a href>
@app.route('/wishlist/toggle/<int:product_id>')
@login_required
def toggle_wishlist(product_id):
    item = Wishlist.query.filter_by(
        user_id=current_user.id, product_id=product_id
    ).first()
    if item:
        db.session.delete(item)
    else:
        db.session.add(Wishlist(user_id=current_user.id, product_id=product_id))
    db.session.commit()
    # Return to wherever the user came from
    return redirect(request.referrer or url_for('wishlist'))
# ══════════════════════════════════════════════════════════
#  CART ROUTES
# ══════════════════════════════════════════════════════════
@app.route('/cart')
@login_required
def cart():
    items = CartItem.query.filter_by(user_id=current_user.id).all()
    total = sum(item.product.price * item.quantity for item in items)
    return render_template('cart.html', items=items, total=total)


@app.route('/add_to_cart/<int:product_id>')
@login_required
def add_to_cart(product_id):
    product = db.session.get(Product, product_id)
    if not product:
        flash('Product not found.', 'danger')
        return redirect(url_for('index'))
    if product.stock <= 0:
        flash(f'Sorry, "{product.name}" is out of stock.', 'danger')
        return redirect(request.referrer or url_for('index'))
    existing = CartItem.query.filter_by(user_id=current_user.id, product_id=product_id).first()
    if existing:
        if existing.quantity >= product.stock:
            flash(f'Only {product.stock} unit(s) available.', 'warning')
            return redirect(url_for('cart'))
        existing.quantity += 1
    else:
        db.session.add(CartItem(user_id=current_user.id, product_id=product_id, quantity=1))
    db.session.commit()
    flash(f'"{product.name}" added to cart!', 'success')
    return redirect(url_for('cart'))


@app.route('/remove_from_cart/<int:item_id>')
@login_required
def remove_from_cart(item_id):
    item = db.session.get(CartItem, item_id)
    if item and item.user_id == current_user.id:
        db.session.delete(item)
        db.session.commit()
        flash('Item removed from cart.', 'info')
    return redirect(url_for('cart'))

@app.route('/cart/update/<int:item_id>', methods=['POST'])
@login_required
def update_cart(item_id):
    item = CartItem.query.filter_by(id=item_id, user_id=current_user.id).first()
    if item:
        qty = int(request.form.get('quantity', 1))
        if qty <= 0:
            db.session.delete(item)
        else:
            item.quantity = qty
        db.session.commit()
    return redirect(url_for('cart'))
# ══════════════════════════════════════════════════════════
#  CHECKOUT & RECEIPT
# ══════════════════════════════════════════════════════════
@app.route('/checkout', methods=['GET', 'POST'])
@login_required
def checkout():
    cart_items = CartItem.query.filter_by(user_id=current_user.id).all()
    if not cart_items:
        flash('Your cart is empty!', 'danger')
        return redirect(url_for('cart'))

    total = sum(item.product.price * item.quantity for item in cart_items)

    if request.method == 'POST':
        payment_method    = request.form.get('payment_method', 'Cash on Delivery')
        phone_number      = request.form.get('phone_number', '').strip()
        delivery_address  = request.form.get('delivery_address', '').strip()
        delivery_area     = request.form.get('delivery_area', '').strip()
        delivery_landmark = request.form.get('delivery_landmark', '').strip()

        try:
            delivery_lat = float(request.form.get('delivery_lat', '') or 0) or None
            delivery_lng = float(request.form.get('delivery_lng', '') or 0) or None
        except ValueError:
            delivery_lat = delivery_lng = None

        new_order = Order(
            user_id           = current_user.id,
            total             = total,
            payment_method    = payment_method,
            phone_number      = phone_number or None,
            status            = 'Pending',
            delivery_address  = delivery_address or None,
            delivery_area     = delivery_area or None,
            delivery_landmark = delivery_landmark or None,
            delivery_lat      = delivery_lat,
            delivery_lng      = delivery_lng,
        )
        db.session.add(new_order)
        db.session.flush()

        for cart_item in cart_items:
            db.session.add(OrderItem(
                order_id   = new_order.id,
                product_id = cart_item.product_id,
                quantity   = cart_item.quantity,
                price      = cart_item.product.price,
            ))
            if cart_item.product.stock >= cart_item.quantity:
                cart_item.product.stock -= cart_item.quantity

        CartItem.query.filter_by(user_id=current_user.id).delete()
        db.session.commit()
        flash(f'Order #{new_order.id} placed successfully!', 'success')
        return redirect(url_for('receipt', order_id=new_order.id))

    return render_template('checkout.html', cart_items=cart_items, total=total)


@app.route('/receipt/<int:order_id>')
@login_required
def receipt(order_id):
    order = db.session.get(Order, order_id)
    if not order or order.user_id != current_user.id:
        flash('Order not found.', 'danger')
        return redirect(url_for('index'))
    return render_template('receipt.html', order=order)


@app.route('/my-orders')
@login_required
def my_orders():
    orders = Order.query.filter_by(user_id=current_user.id).order_by(Order.order_date.desc()).all()
    return render_template('my_orders.html', orders=orders)


@app.route('/track-order/<int:order_id>')
@login_required
def track_order(order_id):
    order = db.session.get(Order, order_id)
    if not order or order.user_id != current_user.id:
        flash('Order not found.', 'danger')
        return redirect(url_for('my_orders'))
    steps     = ['Pending', 'Processing', 'Shipped', 'Out for Delivery', 'Delivered']
    cancelled = order.status == 'Cancelled'
    try:
        current_step = steps.index(order.status)
    except ValueError:
        current_step = 0
    return render_template('track_order.html', order=order, steps=steps, current_step=current_step, cancelled=cancelled)


@app.route('/edit-delivery/<int:order_id>', methods=['GET', 'POST'])
@login_required
def edit_delivery(order_id):
    order = db.session.get(Order, order_id)
    if not order or order.user_id != current_user.id:
        flash('Order not found.', 'danger')
        return redirect(url_for('my_orders'))
    if order.status not in ('Pending', 'Processing'):
        flash('Cannot edit delivery at this stage.', 'warning')
        return redirect(url_for('track_order', order_id=order_id))
    if request.method == 'POST':
        order.delivery_address  = request.form.get('delivery_address', '').strip() or None
        order.delivery_area     = request.form.get('delivery_area', '').strip() or None
        order.delivery_landmark = request.form.get('delivery_landmark', '').strip() or None
        try:
            lat = request.form.get('delivery_lat', '')
            lng = request.form.get('delivery_lng', '')
            order.delivery_lat = float(lat) if lat else None
            order.delivery_lng = float(lng) if lng else None
        except ValueError:
            pass
        db.session.commit()
        flash('Delivery address updated!', 'success')
        return redirect(url_for('track_order', order_id=order_id))
    return render_template('edit_delivery.html', order=order)


# ══════════════════════════════════════════════════════════
#  ADMIN — Dashboard
# ══════════════════════════════════════════════════════════
@app.route('/admin')
@login_required
@admin_required
def admin():
    page         = request.args.get('page', 1, type=int)
    products     = Product.query.order_by(Product.created_at.desc()).paginate(page=page, per_page=10, error_out=False)
    recent_orders = Order.query.order_by(Order.order_date.desc()).limit(10).all()
    categories   = [c[0] for c in db.session.query(Product.category).distinct().all()]
    low_stock    = Product.query.filter(Product.stock > 0, Product.stock <= 5).all()
    paid_orders  = Order.query.filter_by(payment_status='Paid').count()

    return render_template(
        'admin.html',
        products       = products,
        recent_orders  = recent_orders,
        categories     = categories,
        total_products = Product.query.count(),
        total_orders   = Order.query.count(),
        total_users    = User.query.count(),
        out_of_stock   = Product.query.filter(Product.stock <= 0).count(),
        low_stock      = low_stock,
        paid_orders    = paid_orders,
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
@admin_required
def add_product():
    name        = request.form.get('name', '').strip()
    description = request.form.get('description', '').strip()
    category    = request.form.get('category', 'General').strip()
    images_raw  = request.form.get('images', '').strip()
    if not name:
        flash('Product name is required.', 'danger')
        return redirect(url_for('admin'))
    try:
        price = float(request.form.get('price', 0))
        stock = int(request.form.get('stock', 0))
    except ValueError:
        flash('Invalid price or stock.', 'danger')
        return redirect(url_for('admin'))
    image_urls = [url.strip() for url in images_raw.splitlines() if url.strip()]
    db.session.add(Product(name=name, price=price, description=description, category=category, stock=stock, images=image_urls))
    db.session.commit()
    flash(f'Product "{name}" added!', 'success')
    return redirect(url_for('admin'))


@app.route('/admin/product/edit/<int:product_id>', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_product(product_id):
    product = db.session.get(Product, product_id)
    if not product:
        flash('Product not found.', 'danger')
        return redirect(url_for('admin'))
    if request.method == 'POST':
        product.name        = request.form.get('name', '').strip()
        product.description = request.form.get('description', '').strip()
        product.category    = request.form.get('category', 'General').strip()
        images_raw          = request.form.get('images', '').strip()
        try:
            product.price = float(request.form.get('price', 0))
            product.stock = int(request.form.get('stock', product.stock))
        except ValueError:
            flash('Invalid price or stock.', 'danger')
            return redirect(url_for('edit_product', product_id=product_id))
        product.images = [url.strip() for url in images_raw.splitlines() if url.strip()]
        db.session.commit()
        flash(f'Product "{product.name}" updated!', 'success')
        return redirect(url_for('admin'))
    images_text = '\n'.join(product.images) if product.images else ''
    return render_template('edit_product.html', product=product, images_text=images_text)


@app.route('/admin/product/delete/<int:product_id>')
@login_required
@admin_required
def delete_product(product_id):
    product = db.session.get(Product, product_id)
    if product:
        db.session.delete(product)
        db.session.commit()
        flash('Product deleted.', 'info')
    return redirect(url_for('admin'))


# ══════════════════════════════════════════════════════════
#  ADMIN — Orders
# ══════════════════════════════════════════════════════════
@app.route('/admin/orders')
@login_required
@admin_required
def admin_orders():
    status_filter = request.args.get('status', '')
    page          = request.args.get('page', 1, type=int)
    query         = Order.query.order_by(Order.order_date.desc())
    if status_filter:
        query = query.filter_by(status=status_filter)
    orders = query.paginate(page=page, per_page=20, error_out=False)  # ← was .all()
    return render_template('admin_orders.html', orders=orders, current_status=status_filter)


@app.route('/admin/order_details/<int:order_id>')
@login_required
@admin_required
def order_details(order_id):
    order = db.session.get(Order, order_id)
    if not order:
        return jsonify({'error': 'Order not found'}), 404
    return jsonify({
        'id':               order.id,
        'customer':         order.user.username,
        'date':             order.order_date.strftime('%Y-%m-%d %H:%M'),
        'total_ugx':        f"{to_ugx(order.total):,}",
        'delivery_address': order.delivery_address or 'Not provided',
        'delivery_area':    order.delivery_area or '',
        'delivery_landmark':order.delivery_landmark or '',
        'items': [{'name': i.product.name, 'quantity': i.quantity, 'total': f"{to_ugx(i.price * i.quantity):,}"} for i in order.items]
    })


@app.route('/admin/order/update/<int:order_id>', methods=['POST'])
@login_required
@admin_required
def update_order_status(order_id):
    order = db.session.get(Order, order_id)
    if order:
        old_status   = order.status
        order.status = request.form.get('status', order.status)
        db.session.commit()
        if order.user.phone and old_status != order.status:
            send_sms(order.user.phone, f'Jobby Unique Store: Order #{order.id} updated to "{order.status}".')
        if order.user.email and old_status != order.status:
            send_notification_email(
                subject    = f'Order #{order.id} Update — Jobby Unique Store',
                recipients = [order.user.email],
                body       = f'Hi {order.user.username},\n\nYour order #{order.id} status has been updated to: {order.status}.\n\nThank you for shopping with Jobby Unique Store!'
            )
        flash(f'Order #{order.id} updated to "{order.status}".', 'success')
    return redirect(url_for('admin_orders'))


@app.route('/admin/order/delete/<int:order_id>')
@login_required
@admin_required
def delete_order(order_id):
    order = db.session.get(Order, order_id)
    if order:
        db.session.delete(order)
        db.session.commit()
        flash(f'Order #{order_id} deleted.', 'info')
    return redirect(url_for('admin_orders'))

@app.route('/admin/product/restock/<int:product_id>', methods=['POST'])
@login_required
@admin_required
def restock_product(product_id):
    product = db.session.get(Product, product_id)
    if product:
        qty = int(request.form.get('qty', 0))
        if qty > 0:
            product.stock += qty
            db.session.commit()
            flash(f'Added {qty} units to "{product.name}". New stock: {product.stock}.', 'success')
    return redirect(url_for('admin'))
# ══════════════════════════════════════════════════════════
#  ADMIN — User Management (FULL CONTROL)
# ══════════════════════════════════════════════════════════
@app.route('/admin/users')
@login_required
@admin_required
def admin_users():
    search = request.args.get('q', '').strip()
    query  = User.query
    if search:
        query = query.filter(db.or_(
            User.username.ilike(f'%{search}%'),
            User.email.ilike(f'%{search}%'),
        ))
    users = query.order_by(User.created_at.desc()).all()
    return render_template('admin_users.html', users=users, search=search)


@app.route('/admin/user/<int:user_id>')
@login_required
@admin_required
def admin_user_detail(user_id):
    user   = db.session.get(User, user_id)
    if not user:
        abort(404)
    orders = Order.query.filter_by(user_id=user_id).order_by(Order.order_date.desc()).all()
    return render_template('admin_user_detail.html', user=user, orders=orders)


@app.route('/admin/user/toggle/<int:user_id>')
@login_required
@admin_required
def toggle_user(user_id):
    user = db.session.get(User, user_id)
    if not user:
        abort(404)
    if user.id == current_user.id:
        flash('You cannot deactivate your own account.', 'danger')
        return redirect(url_for('admin_users'))
    user.is_active_acct = not user.is_active_acct
    db.session.commit()
    state = 'activated' if user.is_active_acct else 'deactivated'
    flash(f'User "{user.username}" has been {state}.', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/user/make-admin/<int:user_id>')
@login_required
@admin_required
def make_admin(user_id):
    user = db.session.get(User, user_id)
    if not user:
        abort(404)
    if user.id == current_user.id:
        flash('You cannot change your own admin status.', 'danger')
        return redirect(url_for('admin_users'))
    user.is_admin = not user.is_admin
    db.session.commit()
    role = 'promoted to Admin' if user.is_admin else 'demoted to Customer'
    flash(f'"{user.username}" has been {role}.', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/user/reset-password/<int:user_id>', methods=['POST'])
@login_required
@admin_required
def admin_reset_password(user_id):
    user     = db.session.get(User, user_id)
    if not user:
        abort(404)
    new_pw = request.form.get('new_password', '').strip()
    if len(new_pw) < 6:
        flash('Password must be at least 6 characters.', 'danger')
        return redirect(url_for('admin_user_detail', user_id=user_id))
    user.password = generate_password_hash(new_pw)
    user.reset_failed_logins()
    db.session.commit()
    flash(f'Password for "{user.username}" has been reset.', 'success')
    # Notify user by email if they have one
    if user.email:
        send_notification_email(
            subject    = 'Your Password Has Been Reset — Jobby Unique Store',
            recipients = [user.email],
            body       = f'Hi {user.username},\n\nYour account password has been reset by an administrator.\n\nIf you did not request this, please contact support immediately.\n\n— Jobby Unique Store'
        )
    return redirect(url_for('admin_user_detail', user_id=user_id))


@app.route('/admin/user/unlock/<int:user_id>')
@login_required
@admin_required
def admin_unlock_user(user_id):
    user = db.session.get(User, user_id)
    if user:
        user.reset_failed_logins()
        flash(f'"{user.username}" account unlocked.', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/user/delete/<int:user_id>')
@login_required
@admin_required
def admin_delete_user(user_id):
    user = db.session.get(User, user_id)
    if not user:
        abort(404)
    if user.id == current_user.id:
        flash('You cannot delete your own account.', 'danger')
        return redirect(url_for('admin_users'))
    if user.is_admin:
        flash('Cannot delete another admin account.', 'danger')
        return redirect(url_for('admin_users'))
    # Delete related data first
    for order in user.orders:
        db.session.delete(order)
    CartItem.query.filter_by(user_id=user_id).delete()
    db.session.delete(user)
    db.session.commit()
    flash(f'User "{user.username}" deleted permanently.', 'info')
    return redirect(url_for('admin_users'))


# ══════════════════════════════════════════════════════════
#  ADMIN — Store Settings
# ══════════════════════════════════════════════════════════
@app.route('/admin/settings', methods=['GET', 'POST'])
@login_required
@admin_required
def admin_settings():
    settings = StoreSettings.query.first()
    if not settings:
        settings = StoreSettings()
        db.session.add(settings)
        db.session.commit()

    if request.method == 'POST':
        settings.order_email = request.form.get('order_email', '').strip()
        whatsapp_raw         = request.form.get('whatsapp_number', '').strip()
        settings.whatsapp_number = '256' + whatsapp_raw if not whatsapp_raw.startswith('256') else whatsapp_raw
        try:
            settings.usd_to_ugx_rate = float(request.form.get('usd_to_ugx_rate', 3700))
        except ValueError:
            pass
        settings.sms_api_key   = request.form.get('sms_api_key', '').strip() or None
        settings.sms_username  = request.form.get('sms_username', 'sandbox').strip()
        settings.sms_sender_id = request.form.get('sms_sender_id', 'JOBBYSTORE').strip()
        db.session.commit()
        flash('Settings saved!', 'success')
        return redirect(url_for('admin_settings'))

    return render_template('admin_settings.html', settings=settings)


# ══════════════════════════════════════════════════════════
#  ERROR HANDLERS
# ══════════════════════════════════════════════════════════
@app.errorhandler(403)
def forbidden(e):
    return render_template('403.html'), 403

@app.errorhandler(404)
def not_found(e):
    return render_template('404.html'), 404

@app.errorhandler(500)
def server_error(e):
    return render_template('500.html'), 500


# ══════════════════════════════════════════════════════════
#  DATABASE INIT & ENTRY POINT
# ══════════════════════════════════════════════════════════
with app.app_context():
    db.create_all()
    upgrade_db()

    if not User.query.filter_by(username='admin').first():
        db.session.add(User(
            username      = 'admin',
            email         = 'muzunijohn2@gmail.com',
            password      = generate_password_hash('admin123'),
            is_admin      = True,
            is_active_acct = True,
        ))
        db.session.commit()
        print("Default admin created — username: admin | password: admin123")

    if not StoreSettings.query.first():
        db.session.add(StoreSettings())
        db.session.commit()


if __name__ == '__main__':
    app.run(debug=True)
