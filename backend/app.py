import os
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))
from flask_admin import Admin
from flask_admin.contrib.sqla import ModelView
from flask import Flask, render_template, request, redirect, url_for, flash, abort, jsonify, session, send_file
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from flask_mail import Mail, Message
from datetime import datetime, timedelta, timezone
from functools import wraps
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import inspect, text
import atexit, random, secrets, hmac
import time
from urllib.parse import urlparse, urljoin
from flask_wtf.csrf import CSRFProtect, CSRFError
from werkzeug.utils import secure_filename

try:
    import africastalking
    AFRICASTALKING_AVAILABLE = True
except ImportError:
    AFRICASTALKING_AVAILABLE = False

import requests as http_requests
import sendgrid
from sendgrid.helpers.mail import Mail as SGMail, Email, To, Content
import cloudinary
import cloudinary.uploader

#  PATHS — resolve relative to project root (one level up from backend/)

BACKEND     = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_DIR = os.path.join(BACKEND, 'templates')
STATIC_DIR  = os.path.join(BACKEND, 'static')
UPLOAD_DIR  = os.path.join(STATIC_DIR, 'uploads', 'products')

os.makedirs(UPLOAD_DIR, exist_ok=True)

#  APP CONFIGURATION

app = Flask(__name__,
            template_folder=TEMPLATE_DIR,
            static_folder=STATIC_DIR)

# Require a real secret in production; generate an ephemeral one for local dev.
_is_production = bool(os.environ.get('RENDER')) or os.environ.get('FLASK_ENV', '').lower() == 'production'
_secret_key = os.environ.get('SECRET_KEY')
if not _secret_key:
    if _is_production:
        raise RuntimeError('SECRET_KEY environment variable must be set in production')
    _secret_key = secrets.token_hex(32)
app.config['SECRET_KEY'] = _secret_key
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE']  = _is_production
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
app.config['REMEMBER_COOKIE_SECURE']  = _is_production
app.config['WTF_CSRF_TIME_LIMIT'] = 7200

_db_url = os.environ.get('DATABASE_URL') or 'sqlite:///shopease.db'
if _db_url.startswith('postgres://'):
    _db_url = _db_url.replace('postgres://', 'postgresql://', 1)
# Render/Supabase provide postgresql:// URLs; force psycopg2 driver to match
# requirements.txt (psycopg2-binary) and avoid SQLAlchemy selecting psycopg (v3).
if _db_url.startswith('postgresql://') and '+' not in _db_url.split('://', 1)[0]:
    _db_url = _db_url.replace('postgresql://', 'postgresql+psycopg2://', 1)
if 'sslmode' not in _db_url and 'sqlite' not in _db_url:
    _db_url += ('&' if '?' in _db_url else '?') + 'sslmode=require'
app.config['SQLALCHEMY_DATABASE_URI']      = _db_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,
    'pool_recycle': 300,
}
app.config['RECAPTCHA_DISABLED']   = os.environ.get('RECAPTCHA_DISABLED', '').lower() in ('true', '1', 'yes')
app.config['RECAPTCHA_SITE_KEY']   = os.environ.get('RECAPTCHA_SITE_KEY', '') if not app.config['RECAPTCHA_DISABLED'] else ''
app.config['RECAPTCHA_SECRET_KEY'] = os.environ.get('RECAPTCHA_SECRET_KEY', '') if not app.config['RECAPTCHA_DISABLED'] else ''

# Flask-Mail (Gmail SMTP)
app.config['MAIL_SERVER']         = 'smtp.gmail.com'
app.config['MAIL_PORT']           = 587
app.config['MAIL_USE_TLS']        = True
app.config['MAIL_USERNAME']       = os.environ.get('MAIL_USERNAME')
app.config['MAIL_PASSWORD']       = os.environ.get('MAIL_PASSWORD')
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get('MAIL_USERNAME', 'jobbysales@gmail.com')
app.config['MAIL_TIMEOUT']        = 5
app.config['UPLOAD_FOLDER'] = UPLOAD_DIR
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max upload

mail         = Mail(app)
db           = SQLAlchemy(app)
login_manager = LoginManager(app)

# Cloudinary config
cloudinary.config(
    cloud_name = os.environ.get('CLOUDINARY_CLOUD_NAME'),
    api_key    = os.environ.get('CLOUDINARY_API_KEY'),
    api_secret = os.environ.get('CLOUDINARY_API_SECRET'),
)
login_manager.login_view             = 'login'
login_manager.login_message          = 'Please log in to continue.'
login_manager.login_message_category = 'warning'

#  MODELS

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
    two_fa_method   = db.Column(db.String(10),  default='sms')  # 'sms' or 'email'
    otp_code        = db.Column(db.String(6))
    otp_expiry      = db.Column(db.DateTime)
    failed_logins   = db.Column(db.Integer,     default=0)
    locked_until    = db.Column(db.DateTime)
    last_login      = db.Column(db.DateTime)
    deleted_at      = db.Column(db.DateTime,    nullable=True)
    orders          = db.relationship('Order', backref='user', lazy=True)

    @app.context_processor
    def inject_globals():
        cart_count = 0
        wishlist_count = 0
        if current_user.is_authenticated:
            cart_count = CartItem.query.filter_by(user_id=current_user.id).count()
            wishlist_count = Wishlist.query.filter_by(user_id=current_user.id).count()
        else:
            cart_count = get_guest_cart_count()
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
    is_active   = db.Column(db.Boolean,     default=True)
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

class ActivityLog(db.Model):
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    action     = db.Column(db.String(100), nullable=False)  # e.g. 'login', 'checkout'
    detail     = db.Column(db.String(500))
    ip_address = db.Column(db.String(45))
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    user       = db.relationship('User', backref='activity_logs')

class SecureModelView(ModelView):
    def is_accessible(self):
        return current_user.is_authenticated and current_user.is_admin
    def inaccessible_callback(self, name, **kwargs):
        return redirect(url_for('login'))

admin_panel = Admin(app, name='Jobby DB Admin', template_mode='bootstrap4')
admin_panel.add_view(SecureModelView(User,         db.session))
admin_panel.add_view(SecureModelView(Product,      db.session))
admin_panel.add_view(SecureModelView(Order,        db.session))
admin_panel.add_view(SecureModelView(OrderItem,    db.session))
admin_panel.add_view(SecureModelView(ActivityLog,  db.session))
admin_panel.add_view(SecureModelView(StoreSettings,db.session))

# CSRF protection for all custom forms. Flask-Admin ships its own CSRF tokens
# and form handling, so its generated blueprints are exempt from the global
# check (they are still protected by Flask-Admin's SecureForm).
csrf = CSRFProtect(app)
for _admin_blueprint in list(app.blueprints.values()):
    csrf.exempt(_admin_blueprint)

#  DB MIGRATION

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
    add_col('user', 'deleted_at DATETIME')

    add_col('product', 'is_active BOOLEAN DEFAULT 1')
    try:
        with db.engine.connect() as conn:
            conn.execute(text('UPDATE product SET is_active = 1 WHERE is_active IS NULL'))
            conn.commit()
    except Exception as e:
        print(f'[DB Upgrade] product.is_active backfill: {e}')

    add_col('order', 'delivery_address VARCHAR(500)')
    add_col('order', 'delivery_area VARCHAR(200)')
    add_col('order', 'delivery_landmark VARCHAR(200)')
    add_col('order', 'delivery_lat FLOAT')
    add_col('order', 'delivery_lng FLOAT')

    add_col('store_settings', 'sms_api_key VARCHAR(200)')
    add_col('store_settings', "sms_username VARCHAR(100) DEFAULT 'sandbox'")
    add_col('store_settings', "sms_sender_id VARCHAR(20) DEFAULT 'JOBBYSTORE'")

#  HELPERS

@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))

def to_eat(dt):
    """Convert UTC datetime to East Africa Time (UTC+3)."""
    if dt is None:
        return ''
    return (dt.replace(tzinfo=timezone.utc) + timedelta(hours=3)).strftime('%d %b %Y, %H:%M')

def is_safe_redirect_target(target):
    """Return True only for relative URLs on this same host."""
    if not target:
        return False
    ref_url  = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target))
    return (
        test_url.scheme in ('http', 'https')
        and ref_url.netloc == test_url.netloc
    )

def recaptcha_enabled():
    """reCAPTCHA is active only when configured and not explicitly disabled."""
    return bool(app.config.get('RECAPTCHA_SECRET_KEY')) and not app.config.get('RECAPTCHA_DISABLED')

def verify_recaptcha(token):
    if not recaptcha_enabled():
        return True  # disabled for local development or explicitly configured off
    if not token:
        return False
    try:
        resp = http_requests.post(
            'https://www.google.com/recaptcha/api/siteverify',
            data    = {'secret': app.config.get('RECAPTCHA_SECRET_KEY'), 'response': token},
            timeout = 5
        )
        result = resp.json()
        # v3 requires score >= 0.5
        return bool(result.get('success')) and result.get('score', 0) >= 0.5
    except Exception as e:
        print(f'[reCAPTCHA Error] {e}')
        return False  # fail closed; do not let a network error bypass the check
    
def to_ugx(usd_price):
    settings = StoreSettings.query.first()
    rate = settings.usd_to_ugx_rate if settings else 3700
    return int(usd_price * rate)

def get_image_url_for_email(image_path):
    """Get a reliable image URL for emails.

    If already a Cloudinary URL, use as-is.
    Otherwise download the image and re-upload to Cloudinary so email
    clients can render it inline.
    """
    placeholder = 'https://via.placeholder.com/80x80?text=Product'

    if not image_path:
        return placeholder

    # Already a Cloudinary URL — use directly
    if 'cloudinary.com' in image_path:
        return image_path

    # Any other URL — use directly (most email clients fetch public images fine)
    if image_path.startswith('http://') or image_path.startswith('https://'):
        return image_path

    # Local path or fallback — use placeholder
    return placeholder

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            abort(403)
        return f(*args, **kwargs)
    return decorated

def upload_to_cloudinary(file):
    """Upload a file to Cloudinary and return the URL."""
    try:
        result = cloudinary.uploader.upload(
            file,
            folder='jobby_products',
            resource_type='image',
        )
        return result.get('secure_url')
    except Exception as e:
        print(f'[Cloudinary Error] {e}')
        return None

def generate_otp():
    return str(random.randint(100000, 999999))

def safe_send_mail(msg):
    """Send email via SendGrid HTTPS API, falling back to SMTP."""
    sg_key = os.environ.get('SENDGRID_API_KEY')
    sender = os.environ.get('MAIL_DEFAULT_SENDER', 'jobbysales@gmail.com')
    if sg_key:
        try:
            sg = sendgrid.SendGridAPIClient(api_key=sg_key)
            content_type = 'text/html' if msg.html else 'text/plain'
            body = msg.html or msg.body or ''
            sg_msg = SGMail(
                from_email=Email(sender),
                to_emails=[To(r) for r in msg.recipients],
                subject=msg.subject,
            )
            sg_msg.content = [Content(content_type, body)]
            response = sg.send(sg_msg)
            if response.status_code < 300:
                print(f'[SendGrid] Sent to {msg.recipients} — {response.status_code}')
                return True
            else:
                print(f'[SendGrid] Error {response.status_code}: {response.body}')
                return False
        except Exception as e:
            print(f'[SendGrid Error] {e}')
            return False
    else:
        try:
            mail.send(msg)
            return True
        except Exception as e:
            print(f'[Mail Error] {e}')
            return False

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
            <p style="color:#888;font-size:.85rem;margin-bottom:4px;"> Valid for <strong>10 minutes</strong></p>
            <p style="color:#888;font-size:.85rem;"> Never share this code with anyone.</p>
          </div>
        </div>"""
        safe_send_mail(msg)
        return True
    except Exception as e:
        print(f'[OTP Email Error] {e}')
        return False

def send_sms(phone, message):
    settings = StoreSettings.query.first()
    api_key  = (settings.sms_api_key if settings and settings.sms_api_key else None) or os.environ.get('AT_API_KEY')
    username = (settings.sms_username if settings and settings.sms_username else None) or os.environ.get('AT_USERNAME', 'sandbox')
    sender   = (settings.sms_sender_id if settings and settings.sms_sender_id else None) or 'JOBBYSTORE'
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

def send_order_confirmation_email(order, recipient_email):
    """Send rich HTML order confirmation with product images."""
    try:
        settings    = StoreSettings.query.first()
        whatsapp    = settings.whatsapp_number if settings else ''
        store_name  = settings.store_name if settings else 'Jobby Unique Store'

        # Build product rows HTML
        items_html = ''
        for item in order.items:
            raw_img = item.product.images[0] if item.product.images else None
            img_src = get_image_url_for_email(raw_img)
            line_total = to_ugx(item.price * item.quantity)
            items_html += f"""
            <tr>
              <td style="padding:12px 8px;border-bottom:1px solid #EEF2FF;vertical-align:middle;">
                <img src="{img_src}"
                     alt="{item.product.name}"
                     style="width:70px;height:70px;object-fit:cover;border-radius:8px;
                            border:1px solid #e0e0e0;">
              </td>
              <td style="padding:12px 8px;border-bottom:1px solid #EEF2FF;vertical-align:middle;">
                <div style="font-weight:700;color:#1a1a2e;font-size:.95rem;">
                  {item.product.name}
                </div>
                <div style="color:#888;font-size:.8rem;margin-top:2px;">
                  {item.product.category}
                </div>
              </td>
              <td style="padding:12px 8px;border-bottom:1px solid #EEF2FF;
                         text-align:center;vertical-align:middle;color:#555;">
                × {item.quantity}
              </td>
              <td style="padding:12px 8px;border-bottom:1px solid #EEF2FF;
                         text-align:right;vertical-align:middle;font-weight:700;
                         color:#1565C0;">
                UGX {line_total:,}
              </td>
            </tr>"""

        total_ugx = to_ugx(order.total)

        html_body = f"""
        <div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;
                    background:#f4f6fb;padding:24px;">

          <!-- Header -->
          <div style="background:#0A1628;padding:24px;border-radius:12px 12px 0 0;
                      text-align:center;">
            <h2 style="color:#fff;margin:0;font-size:1.5rem;font-family:'Arial Black',sans-serif;">
              JOBBY <span style="color:#FFC107;">UNIQUE STORE</span>
            </h2>
            <p style="color:rgba(255,255,255,.6);margin:6px 0 0;font-size:.85rem;">
              Quality products delivered across Uganda
            </p>
          </div>

          <!-- Success Banner -->
          <div style="background:#1565C0;padding:20px;text-align:center;">
            <div style="font-size:2rem;"></div>
            <h3 style="color:#fff;margin:8px 0 4px;font-size:1.3rem;">
              Order Confirmed!
            </h3>
            <p style="color:rgba(255,255,255,.85);margin:0;font-size:.9rem;">
              Thank you, <strong>{order.user.username}</strong>!
              Your order <strong>#{order.id}</strong> has been received.
            </p>
          </div>

          <!-- Order Meta -->
          <div style="background:#fff;padding:20px;border-left:4px solid #1565C0;">
            <table style="width:100%;font-size:.875rem;color:#555;">
              <tr>
                <td style="padding:4px 0;"><strong style="color:#1a1a2e;">Order #</strong></td>
                <td style="text-align:right;">#{order.id}</td>
              </tr>
              <tr>
                <td style="padding:4px 0;"><strong style="color:#1a1a2e;">Date</strong></td>
                <td style="text-align:right;">
                  {order.order_date.strftime('%d %B %Y, %H:%M')}
                </td>
              </tr>
              <tr>
                <td style="padding:4px 0;"><strong style="color:#1a1a2e;">Payment</strong></td>
                <td style="text-align:right;">{order.payment_method}</td>
              </tr>
              <tr>
                <td style="padding:4px 0;"><strong style="color:#1a1a2e;">Status</strong></td>
                <td style="text-align:right;">
                  <span style="background:#FFF3E0;color:#E65100;padding:2px 10px;
                               border-radius:20px;font-size:.8rem;font-weight:700;">
                    {order.status}
                  </span>
                </td>
              </tr>
              {'<tr><td style="padding:4px 0;"><strong style="color:#1a1a2e;">Delivery</strong></td><td style="text-align:right;">' + order.delivery_address + '</td></tr>' if order.delivery_address else ''}
            </table>
          </div>

          <!-- Products -->
          <div style="background:#fff;padding:20px;margin-top:2px;">
            <h4 style="color:#1565C0;margin:0 0 12px;font-size:1rem;
                       border-bottom:2px solid #EEF2FF;padding-bottom:8px;">
               Items Ordered
            </h4>
            <table style="width:100%;border-collapse:collapse;">
              <thead>
                <tr style="background:#EEF2FF;">
                  <th style="padding:8px;text-align:left;font-size:.8rem;
                             color:#1565C0;">Image</th>
                  <th style="padding:8px;text-align:left;font-size:.8rem;
                             color:#1565C0;">Product</th>
                  <th style="padding:8px;text-align:center;font-size:.8rem;
                             color:#1565C0;">Qty</th>
                  <th style="padding:8px;text-align:right;font-size:.8rem;
                             color:#1565C0;">Total</th>
                </tr>
              </thead>
              <tbody>
                {items_html}
              </tbody>
              <tfoot>
                <tr style="background:#EEF2FF;">
                  <td colspan="3" style="padding:12px 8px;font-weight:700;
                                         color:#1a1a2e;font-size:1rem;">
                    Order Total
                  </td>
                  <td style="padding:12px 8px;text-align:right;font-weight:900;
                             color:#1565C0;font-size:1.1rem;">
                    UGX {total_ugx:,}
                  </td>
                </tr>
              </tfoot>
            </table>
          </div>

          <!-- WhatsApp CTA -->
          <div style="background:#E8F5E9;padding:16px;margin-top:2px;
                      border-radius:0 0 12px 12px;text-align:center;">
            <p style="margin:0;color:#2E7D32;font-size:.875rem;">
              <strong> We'll contact you on WhatsApp</strong>
              (+{whatsapp}) to confirm your delivery.
            </p>
          </div>

          <!-- Footer -->
          <div style="text-align:center;padding:20px 0 0;color:#aaa;font-size:.75rem;">
            © {order.order_date.year} {store_name}. All rights reserved.<br>
            Kampala, Uganda
          </div>
        </div>"""

        msg      = Message(
            subject    = f' Order #{order.id} Confirmed — {store_name}',
            recipients = [recipient_email]
        )
        msg.html = html_body
        msg.body = (
            f"Hi {order.user.username},\n\n"
            f"Your order #{order.id} has been confirmed!\n"
            f"Total: UGX {total_ugx:,}\n"
            f"Payment: {order.payment_method}\n\n"
            f"Thank you for shopping with {store_name}!"
        )
        safe_send_mail(msg)
        return True
    except Exception as e:
        print(f'[Order Email Error] {e}')
        return False

def send_admin_order_email(order):
    """Notify admin of new order with full product details."""
    try:
        settings   = StoreSettings.query.first()
        admin_email = settings.order_email if settings else 'muzunijohn2@gmail.com'

        items_html = ''
        for item in order.items:
            img_src = get_image_url_for_email(
                item.product.images[0] if item.product.images else None
            )
            items_html += f"""
            <tr>
              <td style="padding:8px;border-bottom:1px solid #eee;">
                <img src="{img_src}" style="width:55px;height:55px;
                     object-fit:cover;border-radius:6px;">
              </td>
              <td style="padding:8px;border-bottom:1px solid #eee;">
                <strong>{item.product.name}</strong><br>
                <span style="color:#888;font-size:.8rem;">{item.product.category}</span>
              </td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:center;">
                {item.quantity}
              </td>
              <td style="padding:8px;border-bottom:1px solid #eee;text-align:right;
                         font-weight:700;color:#1565C0;">
                UGX {to_ugx(item.price * item.quantity):,}
              </td>
            </tr>"""

        html_body = f"""
        <div style="font-family:Arial,sans-serif;max-width:580px;margin:0 auto;">
          <div style="background:#C62828;padding:16px;border-radius:8px 8px 0 0;
                      text-align:center;">
            <h2 style="color:#fff;margin:0;font-size:1.2rem;">
               New Order Received — #{order.id}
            </h2>
          </div>
          <div style="background:#fff;padding:20px;border:1px solid #eee;">
            <table style="width:100%;font-size:.875rem;margin-bottom:16px;">
              <tr><td><strong>Customer</strong></td>
                  <td>{order.user.username}</td></tr>
              <tr><td><strong>Email</strong></td>
                  <td>{order.user.email or 'N/A'}</td></tr>
              <tr><td><strong>Phone</strong></td>
                  <td>{order.phone_number or order.user.phone or 'N/A'}</td></tr>
              <tr><td><strong>Payment</strong></td>
                  <td>{order.payment_method}</td></tr>
              <tr><td><strong>Delivery</strong></td>
                  <td>{order.delivery_address or 'Not provided'}</td></tr>
              <tr><td><strong>Date</strong></td>
                  <td>{order.order_date.strftime('%d %B %Y, %H:%M')}</td></tr>
            </table>
            <table style="width:100%;border-collapse:collapse;">
              <thead>
                <tr style="background:#EEF2FF;">
                  <th style="padding:8px;text-align:left;">Image</th>
                  <th style="padding:8px;text-align:left;">Product</th>
                  <th style="padding:8px;text-align:center;">Qty</th>
                  <th style="padding:8px;text-align:right;">Total</th>
                </tr>
              </thead>
              <tbody>{items_html}</tbody>
              <tfoot>
                <tr style="background:#EEF2FF;">
                  <td colspan="3" style="padding:10px 8px;font-weight:700;">
                    ORDER TOTAL
                  </td>
                  <td style="padding:10px 8px;text-align:right;font-weight:900;
                             color:#1565C0;font-size:1.1rem;">
                    UGX {to_ugx(order.total):,}
                  </td>
                </tr>
              </tfoot>
            </table>
          </div>
        </div>"""

        msg      = Message(
            subject    = f' New Order #{order.id} — {order.user.username}',
            recipients = [admin_email]
        )
        msg.html = html_body
        msg.body = f"New order #{order.id} from {order.user.username}. Total: UGX {to_ugx(order.total):,}"
        safe_send_mail(msg)
        return True
    except Exception as e:
        print(f'[Admin Email Error] {e}')
        return False

def send_password_reset_request_email(user):
    """Notify admin that a customer has requested a password reset."""
    try:
        settings    = StoreSettings.query.first()
        admin_email = settings.order_email if settings else 'muzunijohn2@gmail.com'

        html_body = f"""
        <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto;">
          <div style="background:#C62828;padding:16px;border-radius:8px 8px 0 0;text-align:center;">
            <h2 style="color:#fff;margin:0;font-size:1.2rem;">
               <i class="fas fa-key"></i> Password Reset Request
            </h2>
          </div>
          <div style="background:#fff;padding:24px;border:1px solid #eee;border-radius:0 0 8px 8px;">
            <p style="color:#333;margin-bottom:16px;">A customer has requested a password reset. Please generate a new password and send it to their email.</p>
            <table style="width:100%;font-size:.9rem;margin-bottom:20px;border-collapse:collapse;">
              <tr style="background:#f9f9f9;">
                <td style="padding:10px 12px;font-weight:700;border-bottom:1px solid #eee;">Username</td>
                <td style="padding:10px 12px;border-bottom:1px solid #eee;">{user.username}</td>
              </tr>
              <tr>
                <td style="padding:10px 12px;font-weight:700;border-bottom:1px solid #eee;">Email</td>
                <td style="padding:10px 12px;border-bottom:1px solid #eee;">{user.email or 'N/A'}</td>
              </tr>
              <tr style="background:#f9f9f9;">
                <td style="padding:10px 12px;font-weight:700;border-bottom:1px solid #eee;">Phone</td>
                <td style="padding:10px 12px;border-bottom:1px solid #eee;">{user.phone or 'N/A'}</td>
              </tr>
              <tr>
                <td style="padding:10px 12px;font-weight:700;">User ID</td>
                <td style="padding:10px 12px;">#{user.id}</td>
              </tr>
            </table>
            <div style="background:#FFF3E0;border:1px solid #FFE0B2;border-radius:8px;padding:14px;text-align:center;">
              <a href="{request.host_url}admin/user/{user.id}" style="display:inline-block;background:#1565C0;color:#fff;padding:10px 24px;border-radius:8px;text-decoration:none;font-weight:700;font-size:.9rem;">
                <i class="fas fa-tools me-1"></i> Reset Password in Admin Panel
              </a>
            </div>
          </div>
        </div>"""

        msg = Message(
            subject    = f' Password Reset Request — {user.username}',
            recipients = [admin_email]
        )
        msg.html = html_body
        msg.body = (
            f"Password reset requested for:\n"
            f"  Username: {user.username}\n"
            f"  Email:    {user.email or 'N/A'}\n"
            f"  Phone:    {user.phone or 'N/A'}\n"
            f"  User ID:  #{user.id}\n\n"
            f"Please reset their password from the admin panel."
        )
        safe_send_mail(msg)
        return True
    except Exception as e:
        print(f'[Password Reset Email Error] {e}')
        return False

def send_password_reset_confirmation_email(user, new_password):
    """Send the new password to the customer after admin reset."""
    if not user.email:
        return False
    try:
        html_body = f"""
        <div style="font-family:Arial,sans-serif;max-width:520px;margin:0 auto;">
          <div style="background:#2E7D32;padding:16px;border-radius:8px 8px 0 0;text-align:center;">
            <h2 style="color:#fff;margin:0;font-size:1.2rem;">
               <i class="fas fa-check-circle"></i> Your Password Has Been Reset
            </h2>
          </div>
          <div style="background:#fff;padding:24px;border:1px solid #eee;border-radius:0 0 8px 8px;">
            <p style="color:#333;margin-bottom:8px;">Hi <strong>{user.username}</strong>,</p>
            <p style="color:#555;margin-bottom:20px;">Your password has been reset as requested. Here are your new login details:</p>
            <div style="background:#E8F5E9;border:2px dashed #2E7D32;border-radius:10px;padding:20px;text-align:center;margin-bottom:20px;">
              <p style="color:#888;font-size:.8rem;margin-bottom:8px;">Your new password</p>
              <span style="font-size:1.8rem;font-weight:900;letter-spacing:4px;color:#2E7D32;font-family:monospace;">{new_password}</span>
            </div>
            <div style="background:#FFF8E1;border:1px solid #FFE082;border-radius:8px;padding:12px;margin-bottom:16px;">
              <p style="color:#F57F17;font-size:.85rem;margin:0;"><i class="fas fa-exclamation-triangle me-1"></i> <strong>Important:</strong> Please change your password after logging in for security.</p>
            </div>
            <p style="color:#888;font-size:.85rem;">If you did not request this reset, contact us immediately.</p>
          </div>
        </div>"""

        msg = Message(
            subject    = 'Your Jobby Unique Store Password Has Been Reset',
            recipients = [user.email]
        )
        msg.html = html_body
        msg.body = (
            f"Hi {user.username},\n\n"
            f"Your password has been reset.\n"
            f"New password: {new_password}\n\n"
            f"Please change your password after logging in.\n\n"
            f"— Jobby Unique Store"
        )
        safe_send_mail(msg)
        return True
    except Exception as e:
        print(f'[Password Reset Confirmation Error] {e}')
        return False

def get_real_ip():
    """Get real client IP behind Render/proxy."""
    forwarded = request.headers.get('X-Forwarded-For', '').split(',')[0].strip()
    return forwarded or request.remote_addr

def log_activity(action, detail=None, user_id=None):
    try:
        entry = ActivityLog(
            user_id    = user_id or (current_user.id if current_user.is_authenticated else None),
            action     = action,
            detail     = detail,
            ip_address = get_real_ip()
        )
        db.session.add(entry)
        db.session.commit()
    except Exception as e:
        print(f'[ActivityLog Error] {e}')

#  GUEST CART (session-based for unauthenticated users)

def get_guest_cart():
    return session.get('guest_cart', {})

def save_guest_cart(cart):
    session['guest_cart'] = cart

def add_to_guest_cart(product_id):
    cart = get_guest_cart()
    pid = str(product_id)
    cart[pid] = cart.get(pid, 0) + 1
    save_guest_cart(cart)

def remove_from_guest_cart(product_id):
    cart = get_guest_cart()
    cart.pop(str(product_id), None)
    save_guest_cart(cart)

def update_guest_cart_item(product_id, quantity):
    cart = get_guest_cart()
    pid = str(product_id)
    if quantity <= 0:
        cart.pop(pid, None)
    else:
        cart[pid] = quantity
    save_guest_cart(cart)

def get_guest_cart_count():
    return sum(get_guest_cart().values())

def merge_guest_cart_to_db(user):
    cart = get_guest_cart()
    if not cart:
        return
    for pid_str, qty in cart.items():
        product_id = int(pid_str)
        product = db.session.get(Product, product_id)
        if not product or product.stock <= 0:
            continue
        existing = CartItem.query.filter_by(user_id=user.id, product_id=product_id).first()
        if existing:
            existing.quantity = min(existing.quantity + qty, product.stock)
        else:
            db.session.add(CartItem(user_id=user.id, product_id=product_id, quantity=min(qty, product.stock)))
    db.session.commit()
    session.pop('guest_cart', None)

#  BATCH NOTIFICATION SCHEDULER

def send_batch_notifications():
    with app.app_context():
        try:
            one_min_ago    = datetime.now(timezone.utc) - timedelta(seconds=20)
            pending_orders = Order.query.filter(
                Order.notification_sent == False,
                Order.order_date        <= one_min_ago
            ).all()
            if not pending_orders:
                return

            for order in pending_orders:
                try:
                    # Send rich emails
                    if order.user.email:
                        send_order_confirmation_email(order, order.user.email)
                    send_admin_order_email(order)

                    # SMS to user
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
        except Exception as e:
            print(f'[Batch Notification Error] {e}')
            db.session.rollback()

scheduler = BackgroundScheduler()
scheduler.add_job(
    send_batch_notifications,
    'interval',
    seconds=30,
    max_instances=1,
    misfire_grace_time=30
)
scheduler.start()

def _shutdown_scheduler():
    try:
        scheduler.shutdown(wait=False)
    except Exception:
        pass

atexit.register(_shutdown_scheduler)

#  AUTH ROUTES

@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        recaptcha_token = request.form.get('g-recaptcha-response', '')
        if recaptcha_enabled() and not verify_recaptcha(recaptcha_token):
            flash('Security check failed. Please try again.', 'danger')
            return redirect(url_for('register'))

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
        log_activity('register', f'New account created: {username}', user_id=user.id)
        next_page = request.args.get('next')
        flash('Account created! Please log in.', 'success')
        return redirect(url_for('login', next=next_page) if next_page else url_for('login'))

    return render_template('register.html', recaptcha_site=app.config.get('RECAPTCHA_SITE_KEY') if recaptcha_enabled() else None)

@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        recaptcha_token = request.form.get('g-recaptcha-response', '')
        if recaptcha_enabled() and not verify_recaptcha(recaptcha_token):
            flash('Security check failed. Please try again.', 'danger')
            return render_template('login.html',
                recaptcha_site=app.config.get('RECAPTCHA_SITE_KEY') if recaptcha_enabled() else None)
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        user     = User.query.filter_by(username=username).first()

        if not user:
            flash('Invalid username or password.', 'danger')
            return render_template('login.html', recaptcha_site=app.config.get('RECAPTCHA_SITE_KEY') if recaptcha_enabled() else None)

        # Check account active
        if not user.is_active_acct:
            flash('Your account has been deactivated. Please contact support.', 'danger')
            return render_template('login.html', recaptcha_site=app.config.get('RECAPTCHA_SITE_KEY') if recaptcha_enabled() else None)

        # Check lockout
        if user.is_locked():
            flash('Account temporarily locked after too many failed attempts. Try again in 30 minutes.', 'danger')
            return render_template('login.html', recaptcha_site=app.config.get('RECAPTCHA_SITE_KEY') if recaptcha_enabled() else None)

        if check_password_hash(user.password, password):
            user.reset_failed_logins()
            user.last_login = datetime.now(timezone.utc)
            db.session.commit()

            # 2FA required?
            if user.two_fa_enabled:
                otp = generate_otp()
                session['2fa_user_id']   = user.id
                session['2fa_otp']       = otp
                session['2fa_expiry']    = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
                session['2fa_attempts']  = 0
                session['2fa_last_sent'] = datetime.now(timezone.utc).isoformat()

                method = user.two_fa_method or 'email'

                if method == 'sms' and user.phone:
                    sent = send_sms(user.phone, f'Jobby Unique Store: Your login OTP is {otp}. Valid 10 minutes.')
                    if sent:
                        flash(f'OTP sent via SMS to ...{user.phone[-4:]}', 'info')
                    else:
                        flash(f'[DEV] SMS OTP: {otp} (SMS delivery failed)', 'warning')
                elif user.email:
                    sent = send_otp_email(user, otp)
                    if sent:
                        flash(f'OTP sent to {user.email[:3]}***{user.email.split("@")[1]}', 'info')
                    else:
                        flash(f'[DEV] Email OTP: {otp} (email not configured)', 'warning')
                else:
                    flash(f'[DEV] OTP: {otp} (no phone or email set)', 'warning')

                return redirect(url_for('verify_otp'))

            login_user(user)
            merge_guest_cart_to_db(user)
            log_activity('login', f'User {user.username} logged in', user_id=user.id)
            flash(f'Welcome back, {user.username}!', 'success')
            next_page = request.values.get('next')
            return redirect(next_page if is_safe_redirect_target(next_page) else url_for('index'))
        else:
            user.record_failed_login()
            remaining = max(0, 5 - (user.failed_logins or 0))
            flash(f'Invalid password. {remaining} attempt(s) left before lockout.', 'danger')

    return render_template('login.html', recaptcha_site=app.config.get('RECAPTCHA_SITE_KEY') if recaptcha_enabled() else None)

@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    if request.method == 'POST':
        email = request.form.get('email', '').strip()
        if not email:
            flash('Please enter your email address.', 'danger')
            return redirect(url_for('forgot_password'))

        user = User.query.filter_by(email=email).first()
        if user:
            sent = send_password_reset_request_email(user)
            if sent:
                flash('Your reset request has been sent to our team. You will receive a new password at your email shortly.', 'success')
            else:
                flash('Request queued. Our team will process your password reset shortly.', 'info')
        else:
            # Don't reveal whether the email exists — same message either way
            flash('If an account with that email exists, a reset request has been sent.', 'info')
        return redirect(url_for('forgot_password'))
    return render_template('forgot_password.html')

OTP_MAX_ATTEMPTS   = 5
OTP_RESEND_COOLDOWN = 60  # seconds

def clear_otp_session():
    for k in ('2fa_user_id', '2fa_otp', '2fa_expiry',
              '2fa_attempts', '2fa_last_sent'):
        session.pop(k, None)

@app.route('/verify-otp', methods=['GET', 'POST'])
def verify_otp():
    user_id = session.get('2fa_user_id')
    if not user_id:
        return redirect(url_for('login'))

    if request.method == 'POST':
        entered_otp = request.form.get('otp', '').strip()
        stored_otp  = session.get('2fa_otp')
        expiry_str  = session.get('2fa_expiry')
        attempts    = int(session.get('2fa_attempts', 0) or 0)

        if attempts >= OTP_MAX_ATTEMPTS:
            clear_otp_session()
            flash('Too many incorrect codes. Please log in again.', 'danger')
            return redirect(url_for('login'))

        if expiry_str:
            try:
                expiry = datetime.fromisoformat(expiry_str)
            except ValueError:
                expiry = None
            if not expiry or datetime.now(timezone.utc) > expiry:
                clear_otp_session()
                flash('OTP expired. Please log in again.', 'danger')
                return redirect(url_for('login'))

        if stored_otp and entered_otp and hmac.compare_digest(entered_otp, stored_otp):
            user = db.session.get(User, user_id)
            if not user or not user.is_active_acct:
                clear_otp_session()
                flash('Account is no longer available. Please log in again.', 'danger')
                return redirect(url_for('login'))
            clear_otp_session()
            login_user(user)
            log_activity('login', f'User {user.username} logged in via 2FA', user_id=user.id)

            # Merge guest cart into the user's DB cart
            merge_guest_cart_to_db(user)

            flash(f'Welcome back, {user.username}!', 'success')
            return redirect(url_for('index'))
        else:
            attempts += 1
            session['2fa_attempts'] = attempts
            remaining = max(0, OTP_MAX_ATTEMPTS - attempts)
            if remaining == 0:
                clear_otp_session()
                flash('Too many incorrect codes. Please log in again.', 'danger')
                return redirect(url_for('login'))
            flash(f'Invalid OTP. {remaining} attempt(s) remaining.', 'danger')

    user   = db.session.get(User, user_id)
    method = (user.two_fa_method or 'email') if user else 'email'
    return render_template('verify_otp.html', method=method, user=user)


@app.route('/resend-otp', methods=['POST'])
def resend_otp():
    user_id = session.get('2fa_user_id')
    if not user_id:
        return redirect(url_for('login'))

    last_sent_str = session.get('2fa_last_sent')
    if last_sent_str:
        try:
            last_sent = datetime.fromisoformat(last_sent_str)
            elapsed   = (datetime.now(timezone.utc) - last_sent).total_seconds()
            if elapsed < OTP_RESEND_COOLDOWN:
                flash(f'Please wait {int(OTP_RESEND_COOLDOWN - elapsed)} second(s) before requesting another code.', 'warning')
                return redirect(url_for('verify_otp'))
        except ValueError:
            pass

    user = db.session.get(User, user_id)
    if user:
        otp = generate_otp()
        session['2fa_otp']       = otp
        session['2fa_expiry']    = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        session['2fa_last_sent'] = datetime.now(timezone.utc).isoformat()
        method = user.two_fa_method or 'email'
        if method == 'sms' and user.phone:
            sent = send_sms(user.phone, f'Jobby Unique Store: Your new OTP is {otp}. Valid 10 minutes.')
            flash('New OTP sent via SMS.' if sent else f'[DEV] SMS OTP: {otp}', 'info' if sent else 'warning')
        else:
            sent = send_otp_email(user, otp) if user.email else False
            flash('New OTP sent to your email.' if sent else f'[DEV] Email OTP: {otp}', 'info' if sent else 'warning')
    return redirect(url_for('verify_otp'))

@app.route('/logout', methods=['POST'])
@login_required
def logout():
    log_activity('logout', f'User {current_user.username} logged out')
    logout_user()
    flash('You have been logged out.', 'info')
    return redirect(url_for('index'))

#  PROFILE & 2FA SETTINGS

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

#  SHOP ROUTES

@app.route('/')
def index():
    selected_category = request.args.get('category', '').strip()
    search_query      = request.args.get('q', '').strip()

    query = Product.query.filter(Product.is_active.isnot(False))
    if selected_category:
        query = query.filter_by(category=selected_category)
    if search_query:
        query = query.filter(db.or_(
            Product.name.ilike(f'%{search_query}%'),
            Product.description.ilike(f'%{search_query}%'),
            Product.category.ilike(f'%{search_query}%'),
        ))

    products   = query.order_by(Product.created_at.desc()).all()
    categories = [c[0] for c in db.session.query(Product.category).filter(Product.is_active.isnot(False)).distinct().all()]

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
    if not product or product.is_active is False:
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
def product_detail(product_id):
    product = db.session.get(Product, product_id)
    if not product or product.is_active is False:
        abort(404)

    # Handle review submission — login required only for POST
    if request.method == 'POST':
        if not current_user.is_authenticated:
            flash('Please log in to write a review.', 'warning')
            return redirect(url_for('login'))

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
    results = Product.query.filter(
        Product.is_active.isnot(False),
        db.or_(
            Product.name.ilike(f'%{q}%'),
            Product.description.ilike(f'%{q}%'),
            Product.category.ilike(f'%{q}%'),
        )
    ).limit(5).all()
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
    items = Wishlist.query.join(Product).filter(
        Wishlist.user_id == current_user.id,
        Product.is_active.isnot(False)
    ).all()
    return render_template('wishlist.html', items=items)

# Toggle (add/remove) wishlist item — POST so it is covered by CSRF protection
@app.route('/wishlist/toggle/<int:product_id>', methods=['POST'])
@login_required
def toggle_wishlist(product_id):
    product = db.session.get(Product, product_id)
    if not product or product.is_active is False:
        flash('Product is no longer available.', 'danger')
        return redirect(url_for('wishlist'))
    item = Wishlist.query.filter_by(
        user_id=current_user.id, product_id=product_id
    ).first()
    if item:
        db.session.delete(item)
    else:
        db.session.add(Wishlist(user_id=current_user.id, product_id=product_id))
    db.session.commit()
    # Return to wherever the user came from
    target = request.referrer if is_safe_redirect_target(request.referrer) else url_for('wishlist')
    return redirect(target)

#  CART ROUTES

@app.route('/cart')
def cart():
    if current_user.is_authenticated:
        items = CartItem.query.filter_by(user_id=current_user.id).all()
        total = sum(item.product.price * item.quantity for item in items)
        return render_template('cart.html', items=items, total=total, is_guest=False)
    else:
        guest_cart = get_guest_cart()
        items = []
        total = 0
        for pid_str, qty in guest_cart.items():
            product = db.session.get(Product, int(pid_str))
            if product:
                items.append({'product': product, 'quantity': qty, 'product_id': int(pid_str)})
                total += product.price * qty
        return render_template('cart.html', items=items, total=total, is_guest=True)

@app.route('/add_to_cart/<int:product_id>', methods=['POST'])
def add_to_cart(product_id):
    product = db.session.get(Product, product_id)
    if not product or product.is_active is False:
        flash('Product not found.', 'danger')
        return redirect(url_for('index'))
    if product.stock <= 0:
        flash(f'Sorry, "{product.name}" is out of stock.', 'danger')
        target = request.referrer if is_safe_redirect_target(request.referrer) else url_for('index')
        return redirect(target)
    if current_user.is_authenticated:
        existing = CartItem.query.filter_by(user_id=current_user.id, product_id=product_id).first()
        if existing:
            if existing.quantity >= product.stock:
                flash(f'Only {product.stock} unit(s) available.', 'warning')
                return redirect(url_for('cart'))
            existing.quantity += 1
        else:
            db.session.add(CartItem(user_id=current_user.id, product_id=product_id, quantity=1))
        db.session.commit()
    else:
        guest_cart = get_guest_cart()
        current_qty = guest_cart.get(str(product_id), 0)
        if current_qty >= product.stock:
            flash(f'Only {product.stock} unit(s) available.', 'warning')
            return redirect(url_for('cart'))
        add_to_guest_cart(product_id)
    flash(f'"{product.name}" added to cart!', 'success')
    return redirect(url_for('cart'))

@app.route('/remove_from_cart/<int:product_id>', methods=['POST'])
def remove_from_cart(product_id):
    if current_user.is_authenticated:
        item = CartItem.query.filter_by(user_id=current_user.id, product_id=product_id).first()
        if item:
            db.session.delete(item)
            db.session.commit()
    else:
        remove_from_guest_cart(product_id)
    flash('Item removed from cart.', 'info')
    return redirect(url_for('cart'))

@app.route('/cart/update/<int:product_id>', methods=['POST'])
def update_cart(product_id):
    try:
        qty = int(request.form.get('quantity', 1))
    except (TypeError, ValueError):
        qty = 1

    product = db.session.get(Product, product_id)
    max_stock = (product.stock or 0) if product and product.is_active is not False else 0

    if current_user.is_authenticated:
        item = CartItem.query.filter_by(user_id=current_user.id, product_id=product_id).first()
        if item:
            if qty <= 0:
                db.session.delete(item)
            elif max_stock <= 0:
                flash('That product is no longer available.', 'danger')
                db.session.delete(item)
            elif qty > max_stock:
                flash(f'Only {max_stock} unit(s) of "{product.name}" available.', 'warning')
            else:
                item.quantity = qty
            db.session.commit()
    else:
        if qty <= 0 or max_stock <= 0:
            update_guest_cart_item(product_id, 0)
        elif qty > max_stock:
            flash(f'Only {max_stock} unit(s) available.', 'warning')
        else:
            update_guest_cart_item(product_id, qty)
    return redirect(url_for('cart'))

@app.route('/admin/database')
@login_required
@admin_required
def admin_database():
    tables = {
        'users':    User.query.order_by(User.created_at.desc()).all(),
        'orders':   Order.query.order_by(Order.order_date.desc()).all(),
        'products': Product.query.order_by(Product.created_at.desc()).all(),
        'activity': ActivityLog.query.order_by(ActivityLog.created_at.desc()).limit(100).all(),
    }
    return render_template('admin_database.html', tables=tables)

#  REVERSE GEOCODING

_geocode_cache = {}


@app.route('/api/reverse-geocode')
@login_required
def reverse_geocode():
    """Proxy reverse geocoding so checkout does not depend on Nominatim.

    Nominatim refuses requests from this host, and browser-side calls are
    subject to CORS/tracking protection. Photon gives street-level results;
    BigDataCloud is the locality-level fallback.
    """
    lat = request.args.get('lat', type=float)
    lng = request.args.get('lng', type=float)
    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        return jsonify({'error': 'invalid_coordinates'}), 400

    cache_key = (round(lat, 4), round(lng, 4))
    cached = _geocode_cache.get(cache_key)
    if cached and (datetime.now(timezone.utc) - cached[0]).total_seconds() < 3600:
        return jsonify(cached[1])

    headers = {'User-Agent': 'JobbyStore/1.0 (capstone demo)', 'Accept': 'application/json'}
    result = None

    try:
        resp = http_requests.get(
            'https://photon.komoot.io/reverse',
            params={'lat': lat, 'lon': lng},
            headers=headers,
            timeout=8,
        )
        if resp.ok:
            features = (resp.json() or {}).get('features') or []
            if features:
                props = features[0].get('properties') or {}
                road = ' '.join(v for v in [props.get('housenumber'), props.get('street')] if v) \
                    or props.get('name', '')
                city = (props.get('city') or props.get('town') or
                        props.get('village') or props.get('county') or '')
                suburb = props.get('locality') or props.get('district') or ''
                result = {
                    'road': road,
                    'suburb': suburb,
                    'city': city,
                    'state': props.get('state', ''),
                    'country': props.get('country', ''),
                    'display_name': ', '.join(v for v in
                        [road, suburb, city, props.get('state'), props.get('country')] if v),
                }
    except Exception:
        result = None

    if not result:
        try:
            resp = http_requests.get(
                'https://api.bigdatacloud.net/data/reverse-geocode-client',
                params={'latitude': lat, 'longitude': lng, 'localityLanguage': 'en'},
                headers=headers,
                timeout=8,
            )
            if resp.ok:
                payload = resp.json() or {}
                city = payload.get('city') or payload.get('locality') or ''
                locality = payload.get('locality') or ''
                result = {
                    'road': '',
                    'suburb': locality if locality != city else '',
                    'city': city,
                    'state': payload.get('principalSubdivision', ''),
                    'country': payload.get('countryName', ''),
                    'display_name': ', '.join(v for v in
                        [city, payload.get('principalSubdivision'), payload.get('countryName')] if v),
                }
        except Exception:
            result = None

    if not result:
        return jsonify({'error': 'lookup_failed'}), 502

    _geocode_cache[cache_key] = (datetime.now(timezone.utc), result)
    if len(_geocode_cache) > 500:
        for stale_key in list(_geocode_cache)[:250]:
            _geocode_cache.pop(stale_key, None)
    return jsonify(result)


#  FORWARD GEOCODING (address search)

_geocode_search_cache = {}
_geocode_search_hits = {}


@app.route('/api/geocode')
@login_required
def geocode_search():
    """Forward geocoding proxy so customers can pin a place by name.

    Browsers cannot call Photon directly (no CORS header), and the public
    Nominatim instance refuses requests from this host.
    """
    q = (request.args.get('q') or '').strip()
    if not (3 <= len(q) <= 120):
        return jsonify({'error': 'invalid_query'}), 400

    # Simple per-client throttle: 20 searches per minute.
    client = (request.headers.get('X-Forwarded-For') or request.remote_addr or '?').split(',')[0].strip()
    now = time.time()
    hits = [t for t in _geocode_search_hits.get(client, []) if now - t < 60]
    if len(hits) >= 20:
        return jsonify({'error': 'rate_limited'}), 429
    hits.append(now)
    _geocode_search_hits[client] = hits
    if len(_geocode_search_hits) > 500:
        for stale in list(_geocode_search_hits)[:250]:
            _geocode_search_hits.pop(stale, None)

    lat = request.args.get('lat', default=0.3476, type=float)
    lng = request.args.get('lng', default=32.5825, type=float)
    if lat is None or lng is None or not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        lat, lng = 0.3476, 32.5825

    cache_key = (q.lower(), round(lat, 2), round(lng, 2))
    cached = _geocode_search_cache.get(cache_key)
    if cached and now - cached[0] < 3600:
        return jsonify({'results': cached[1]})

    try:
        resp = http_requests.get(
            'https://photon.komoot.io/api/',
            params={'q': q, 'limit': 8, 'lat': lat, 'lon': lng, 'lang': 'en'},
            headers={'User-Agent': 'JobbyStore/1.0 (capstone demo)', 'Accept': 'application/json'},
            timeout=8,
        )
        features = ((resp.json() or {}).get('features') or []) if resp.ok else []
    except Exception:
        features = []

    results = []
    for feature in features:
        props = feature.get('properties') or {}
        coords = (feature.get('geometry') or {}).get('coordinates') or []
        if len(coords) != 2:
            continue
        road = ' '.join(v for v in [props.get('housenumber'), props.get('street')] if v)
        name = props.get('name') or ''
        locality = props.get('locality') or props.get('district') or ''
        city = props.get('city') or props.get('town') or props.get('village') or ''
        country = props.get('country') or ''
        label = ', '.join(dict.fromkeys(
            v for v in [name, road, locality, city, country] if v)) or q
        results.append({
            'label': label,
            'road': road or name,
            'suburb': locality,
            'city': city,
            'state': props.get('state') or '',
            'country': country,
            'lat': float(coords[1]),
            'lng': float(coords[0]),
            'uganda': (props.get('countrycode') or '').upper() == 'UG',
        })

    # Ugandan matches first, then the rest.
    results.sort(key=lambda r: not r['uganda'])
    results = results[:5]

    _geocode_search_cache[cache_key] = (now, results)
    if len(_geocode_search_cache) > 300:
        for stale in list(_geocode_search_cache)[:150]:
            _geocode_search_cache.pop(stale, None)
    return jsonify({'results': results})


#  CHECKOUT & RECEIPT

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

        # Validate stock before creating the order. This must happen for every
        # line so an order is never created with unavailable quantities.
        stock_errors = []
        for cart_item in cart_items:
            product = cart_item.product
            if not product or product.is_active is False:
                stock_errors.append(
                    f'"{product.name if product else "A product"}" is no longer available.'
                )
            elif cart_item.quantity < 1:
                stock_errors.append(f'Invalid quantity for "{product.name}".')
            elif cart_item.quantity > (product.stock or 0):
                stock_errors.append(
                    f'Only {product.stock} unit(s) of "{product.name}" available '
                    f'(your cart has {cart_item.quantity}).'
                )
        if stock_errors:
            for message in stock_errors:
                flash(message, 'danger')
            flash('Please update your cart before checking out.', 'warning')
            return redirect(url_for('cart'))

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
            cart_item.product.stock -= cart_item.quantity

        CartItem.query.filter_by(user_id=current_user.id).delete()
        db.session.commit()
        log_activity('checkout', f'Order #{new_order.id} placed. Total: UGX {to_ugx(new_order.total):,}')

        # Send rich emails
        if current_user.email:
            send_order_confirmation_email(new_order, current_user.email)
        send_admin_order_email(new_order)
        new_order.notification_sent = True
        db.session.commit()

        flash(f'Order #{new_order.id} placed successfully!', 'success')
        return redirect(url_for('receipt', order_id=new_order.id))
    
    return render_template('checkout.html', cart_items=cart_items, total=total)

#  Mobile Money Payment Route

@app.route('/mobilemoney/pay/<int:order_id>', methods=['POST'])
@login_required
def mobilemoney_pay(order_id):
    order = db.session.get(Order, order_id)
    if not order or order.user_id != current_user.id:
        flash('Order not found.', 'danger')
        return redirect(url_for('index'))

    phone  = request.form.get('mm_phone', '').strip()
    network = request.form.get('mm_network', 'MTN').strip()

    if not phone:
        flash('Please enter your mobile money number.', 'danger')
        return redirect(url_for('receipt', order_id=order_id))

    # Normalize phone number
    if phone.startswith('0'):
        phone = '256' + phone[1:]
    elif not phone.startswith('256'):
        phone = '256' + phone

    ugx_total = to_ugx(order.total)
    flw_key   = os.environ.get('FLUTTERWAVE_SECRET_KEY') or os.environ.get('FLW_SECRET_KEY')

    if not flw_key:
        flash('[DEV] Mobile Money not configured. Add FLUTTERWAVE_SECRET_KEY to .env', 'warning')
        return redirect(url_for('receipt', order_id=order_id))

    try:
        payload = {
            'phone_number': phone,
            'amount':       ugx_total,
            'currency':     'UGX',
            'email':        current_user.email or f'{current_user.username}@jobby.ug',
            'tx_ref':       f'JOBBY-{order_id}-{int(datetime.now().timestamp())}',
            'network':      network,  # 'MTN' or 'AIRTEL'
            'fullname':     current_user.username,
            'meta': {
                'order_id': order_id,
                'user_id':  current_user.id,
            }
        }
        response = http_requests.post(
            'https://api.flutterwave.com/v3/charges?type=mobile_money_uganda',
            json    = payload,
            headers = {
                'Authorization': f'Bearer {flw_key}',
                'Content-Type':  'application/json',
            },
            timeout = 30
        )
        data = response.json()

        if data.get('status') == 'success':
            order.payment_method = f'{network} Mobile Money'
            order.payment_status = 'Processing'
            db.session.commit()
            log_activity('payment',
                f'{network} MoMo payment initiated for Order #{order_id}',
                user_id=current_user.id)
            flash(f' Payment request sent! Check your phone ({phone[-4:]}***) '
                  f'to approve the {network} Mobile Money payment of '
                  f'UGX {ugx_total:,}.', 'success')
        else:
            error_msg = data.get('message', 'Payment failed')
            flash(f'Mobile Money payment failed: {error_msg}', 'danger')

    except Exception as e:
        print(f'[MoMo Error] {e}')
        flash('Mobile Money payment could not be processed. Please try again.', 'danger')

    return redirect(url_for('receipt', order_id=order_id))

@app.route('/mobilemoney/webhook', methods=['POST'])
@csrf.exempt
def mobilemoney_webhook():
    """Flutterwave webhook to confirm payment completion."""
    signature = request.headers.get('verif-hash', '')
    expected  = (os.environ.get('FLUTTERWAVE_WEBHOOK_HASH')
                 or os.environ.get('FLW_WEBHOOK_KEY')
                 or '')

    # Never accept a webhook when no shared secret is configured, and compare
    # in constant time to avoid leaking the expected value.
    if not expected or not signature or not hmac.compare_digest(signature, expected):
        return jsonify({'status': 'unauthorized'}), 401

    data    = request.get_json(silent=True) or {}
    payload = data.get('data', {}) or {}
    status  = payload.get('status')
    tx_ref  = payload.get('tx_ref', '') or ''
    currency = (payload.get('currency') or '').upper()

    if status != 'successful' or not tx_ref.startswith('JOBBY-'):
        return jsonify({'status': 'ignored'}), 200

    try:
        parts = tx_ref.split('-')
        if len(parts) < 3:
            raise ValueError('Malformed transaction reference')
        order_id = int(parts[1])
        order    = db.session.get(Order, order_id)
        if not order:
            return jsonify({'status': 'order_not_found'}), 404

        # Idempotency: repeated webhook deliveries must not change anything.
        if order.payment_status == 'Paid':
            return jsonify({'status': 'already_processed'}), 200

        # Independently verify the amount and currency against the order.
        try:
            paid_amount = float(payload.get('amount'))
        except (TypeError, ValueError):
            return jsonify({'status': 'invalid_amount'}), 400

        expected_amount = to_ugx(order.total)
        if currency != 'UGX' or abs(paid_amount - expected_amount) > 0.5:
            print(f'[Webhook] Amount mismatch for Order #{order_id}: '
                  f'got {paid_amount} {currency}, expected {expected_amount} UGX')
            return jsonify({'status': 'amount_mismatch'}), 400

        order.payment_status = 'Paid'
        db.session.commit()
        log_activity('payment',
            f'Mobile Money payment confirmed for Order #{order_id}')
    except Exception as e:
        print(f'[Webhook Error] {e}')
        return jsonify({'status': 'error'}), 400

    return jsonify({'status': 'ok'})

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
    page   = request.args.get('page', 1, type=int)
    orders = Order.query.filter_by(user_id=current_user.id)\
                        .order_by(Order.order_date.desc())\
                        .paginate(page=page, per_page=10, error_out=False)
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

#  ADMIN — Dashboard

@app.route('/admin')
@login_required
@admin_required
def admin():
    page         = request.args.get('page', 1, type=int)
    products     = Product.query.filter(Product.is_active.isnot(False)).order_by(Product.created_at.desc()).paginate(page=page, per_page=10, error_out=False)
    recent_orders = Order.query.order_by(Order.order_date.desc()).limit(10).all()
    categories   = [c[0] for c in db.session.query(Product.category).filter(Product.is_active.isnot(False)).distinct().all()]
    low_stock    = Product.query.filter(Product.is_active.isnot(False), Product.stock > 0, Product.stock <= 5).all()
    paid_orders  = Order.query.filter_by(payment_status='Paid').count()

    return render_template(
        'admin.html',
        products       = products,
        recent_orders  = recent_orders,
        categories     = categories,
        total_products = Product.query.filter(Product.is_active.isnot(False)).count(),
        total_orders   = Order.query.count(),
        total_users    = User.query.filter(User.deleted_at.is_(None)).count(),
        out_of_stock   = Product.query.filter(Product.is_active.isnot(False), Product.stock <= 0).count(),
        low_stock      = low_stock,
        paid_orders    = paid_orders,
    )

#  ADMIN — Product Management

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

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

     # Handle uploaded files via Cloudinary

    uploaded_files = request.files.getlist('product_image')
    for file in uploaded_files:
        if file and file.filename and allowed_file(file.filename):
            url = upload_to_cloudinary(file)
            if url:
                image_urls.append(url)
            else:
                # Fallback to local storage
                os.makedirs(UPLOAD_DIR, exist_ok=True)
                filename = secure_filename(file.filename)
                filename = f"{int(time.time())}_{filename}"
                save_path = os.path.join(UPLOAD_DIR, filename)
                file.save(save_path)
                image_urls.append(f'/static/uploads/products/{filename}')
    db.session.add(Product(name=name, price=price, description=description, category=category, stock=stock, images=image_urls))
    db.session.commit()
    log_activity('add_product', f'Product "{name}" added by admin')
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

        image_urls = [url.strip() for url in images_raw.splitlines() if url.strip()]

        # Handle uploaded files via Cloudinary
        uploaded_files = request.files.getlist('product_image')
        for file in uploaded_files:
            if file and file.filename and allowed_file(file.filename):
                url = upload_to_cloudinary(file)
                if url:
                    image_urls.append(url)
                else:
                    os.makedirs(UPLOAD_DIR, exist_ok=True)
                    filename  = secure_filename(file.filename)
                    filename  = f"{int(time.time())}_{filename}"
                    save_path = os.path.join(UPLOAD_DIR, filename)
                    file.save(save_path)
                    image_urls.append(f'/static/uploads/products/{filename}')

        # Keep existing images if no new ones provided
        product.images = image_urls if image_urls else product.images
        db.session.commit()
        log_activity('edit_product', f'Product "{product.name}" updated by admin')
        flash(f'Product "{product.name}" updated!', 'success')
        return redirect(url_for('admin'))

    images_text = '\n'.join(product.images) if product.images else ''
    return render_template('edit_product.html', product=product, images_text=images_text)

@app.route('/admin/product/delete/<int:product_id>', methods=['POST'])
@login_required
@admin_required
def delete_product(product_id):
    product = db.session.get(Product, product_id)
    if product:
        # Soft delete: preserve OrderItem and Review history.
        product.is_active = False
        CartItem.query.filter_by(product_id=product_id).delete()
        Wishlist.query.filter_by(product_id=product_id).delete()
        db.session.commit()
        log_activity('delete_product', f'Product #{product_id} deactivated by admin')
        flash(f'Product "{product.name}" removed from the store (order history kept).', 'info')
    return redirect(url_for('admin'))

#  ADMIN — Orders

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
        log_activity('order_status', f'Order #{order.id} updated to "{order.status}"')
        if old_status != order.status:
            if order.user.phone:
                send_sms(order.user.phone,
                    f'Jobby Unique Store: Order #{order.id} updated to "{order.status}".')
            if order.user.email:
                try:
                    settings   = StoreSettings.query.first()
                    store_name = settings.store_name if settings else 'Jobby Unique Store'
                    msg = Message(
                        subject    = f'Order #{order.id} Update — {store_name}',
                        recipients = [order.user.email]
                    )
                    msg.body = (f'Hi {order.user.username},\n\n'
                                f'Your order #{order.id} status has been updated to: '
                                f'{order.status}.\n\nThank you for shopping with {store_name}!')
                    safe_send_mail(msg)
                except Exception as e:
                    print(f'[Status Email Error] {e}')
        flash(f'Order #{order.id} updated to "{order.status}".', 'success')
    return redirect(url_for('admin_orders'))

@app.route('/admin/order/delete/<int:order_id>', methods=['POST'])
@login_required
@admin_required
def delete_order(order_id):
    order = db.session.get(Order, order_id)
    if order:
        db.session.delete(order)
        db.session.commit()
        log_activity('delete_order', f'Order #{order_id} deleted by admin')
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

#  ADMIN — User Management (FULL CONTROL)

@app.route('/admin/users')
@login_required
@admin_required
def admin_users():
    search = request.args.get('q', '').strip()
    query  = User.query.filter(User.deleted_at.is_(None))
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

@app.route('/admin/user/toggle/<int:user_id>', methods=['POST'])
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

@app.route('/admin/user/make-admin/<int:user_id>', methods=['POST'])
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
    # Notify user by email with their new password
    if user.email:
        sent = send_password_reset_confirmation_email(user, new_pw)
        if sent:
            flash(f'New password sent to {user.email}.', 'info')
        else:
            flash(f'Could not email {user.email} — share the new password manually.', 'warning')
    return redirect(url_for('admin_user_detail', user_id=user_id))

@app.route('/admin/user/unlock/<int:user_id>', methods=['POST'])
@login_required
@admin_required
def admin_unlock_user(user_id):
    user = db.session.get(User, user_id)
    if user:
        user.reset_failed_logins()
        flash(f'"{user.username}" account unlocked.', 'success')
    return redirect(url_for('admin_users'))

@app.route('/admin/user/delete/<int:user_id>', methods=['POST'])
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
    if user.deleted_at:
        flash('This account has already been deleted.', 'info')
        return redirect(url_for('admin_users'))

    original_name = user.username
    # Anonymize instead of deleting so orders, reviews and activity history
    # remain intact and attributable to a non-identifying account.
    user.username        = f'deleted_user_{user.id}'
    user.email           = None
    user.phone           = None
    user.password        = generate_password_hash(secrets.token_hex(32))
    user.is_active_acct  = False
    user.is_admin        = False
    user.two_fa_enabled  = False
    user.otp_code        = None
    user.otp_expiry      = None
    user.failed_logins   = 0
    user.locked_until    = None
    user.deleted_at      = datetime.now(timezone.utc)
    CartItem.query.filter_by(user_id=user_id).delete()
    Wishlist.query.filter_by(user_id=user_id).delete()
    db.session.commit()
    log_activity('delete_user', f'User "{original_name}" anonymized by admin')
    flash(f'User "{original_name}" deleted (order history preserved).', 'info')
    return redirect(url_for('admin_users'))

#  ADMIN — Reports

@app.route('/admin/reports')
@login_required
@admin_required
def admin_reports():
    period = request.args.get('period', 'weekly')
    return render_template('admin_reports.html', period=period)

@app.route('/admin/reports/data')
@login_required
@admin_required
def admin_reports_data():
    from collections import defaultdict
    period = request.args.get('period', 'weekly')
    now    = datetime.now(timezone.utc)

    if period == 'monthly':
        start = now - timedelta(days=30)
        fmt   = '%d %b'
        days  = 30
    elif period == 'annual':
        start = now - timedelta(days=365)
        fmt   = '%b %Y'
        days  = 365
    else:
        start = now - timedelta(days=7)
        fmt   = '%a %d %b'
        days  = 7

    all_labels = [(start + timedelta(days=i)).strftime(fmt) for i in range(days + 1)]
    orders     = Order.query.filter(Order.order_date >= start).all()

    revenue_by_date = defaultdict(float)
    orders_by_date  = defaultdict(int)
    for o in orders:
        key = o.order_date.strftime(fmt)
        revenue_by_date[key] += to_ugx(o.total)
        orders_by_date[key]  += 1

    sales        = [round(revenue_by_date.get(l, 0), 2) for l in all_labels]
    order_counts = [orders_by_date.get(l, 0) for l in all_labels]

    total_revenue = sum(to_ugx(o.total) for o in orders)
    paid_revenue  = sum(to_ugx(o.total) for o in orders if o.payment_status == 'Paid')
    total_orders  = len(orders)
    avg_order     = round(total_revenue / total_orders, 2) if total_orders else 0

    status_counts  = defaultdict(int)
    payment_counts = defaultdict(int)
    for o in orders:
        status_counts[o.status]          += 1
        payment_counts[o.payment_method] += 1

    status_split  = [{'status': k, 'count': v} for k, v in status_counts.items()]
    payment_split = [{'method': k, 'count': v} for k, v in payment_counts.items()]

    product_qty     = defaultdict(int)
    product_revenue = defaultdict(float)
    product_names   = {}
    for o in orders:
        for item in o.items:
            product_qty[item.product_id]     += item.quantity
            product_revenue[item.product_id] += to_ugx(item.price * item.quantity)
            product_names[item.product_id]    = item.product.name

    top_products = sorted(
        [{'name': product_names[pid], 'qty': product_qty[pid],
          'revenue': round(product_revenue[pid], 2)} for pid in product_qty],
        key=lambda x: x['qty'], reverse=True
    )[:10]

    products = Product.query.filter(Product.is_active.isnot(False)).order_by(Product.stock.asc()).all()
    stock = [{'name': p.name, 'stock': p.stock,
              'out': p.stock <= 0, 'low': 0 < p.stock <= 5} for p in products]

    recent_activity = ActivityLog.query.order_by(
        ActivityLog.created_at.desc()
    ).limit(50).all()
    activity_data = [{
        'action': a.action,
        'detail': a.detail or '',
        'user':   a.user.username if a.user else 'System',
        'ip':     a.ip_address or '',
        'time': (a.created_at.replace(tzinfo=timezone.utc) + timedelta(hours=3)).strftime('%d %b %Y, %H:%M')
    } for a in recent_activity]

    return jsonify({
        'summary': {
            'total_orders':  total_orders,
            'total_revenue': round(total_revenue, 2),
            'paid_revenue':  round(paid_revenue, 2),
            'avg_order':     avg_order,
        },
        'labels':        all_labels,
        'sales':         sales,
        'order_counts':  order_counts,
        'status_split':  status_split,
        'payment_split': payment_split,
        'top_products':  top_products,
        'stock':         stock,
        'activity':      activity_data,
    })

@app.route('/admin/reports/download/pdf')
@login_required
@admin_required
def download_report_pdf():
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle,
                                     Paragraph, Spacer, Image, HRFlowable)
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from io import BytesIO
    from collections import defaultdict
    import copy as _copy
    # Charts are optional. If matplotlib can't load (for example a Windows
    # Application Control policy blocks its DLLs), still build the PDF,
    # just without the charts instead of failing the whole download.
    plt = None
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        import matplotlib.path as _mpath

        # Fix infinite recursion in matplotlib Path.__deepcopy__ on Python 3.14
        def _safe_path_deepcopy(self, memo=None):
            return _mpath.Path(self.vertices.copy(),
                               self.codes.copy() if self.codes is not None else None)
        _mpath.Path.__deepcopy__ = _safe_path_deepcopy
    except Exception as _chart_error:
        print(f'[PDF] Charts disabled: {_chart_error}')

    # ── Chart helpers ─────────────────────────────────────
    def make_bar_chart(labels, values, color='#1565C0', figsize=(7, 2.5)):
        fig, ax = plt.subplots(figsize=figsize)
        ax.bar(labels, values, color=color, edgecolor='white', linewidth=0.5)
        ax.set_facecolor('#F8F9FF')
        fig.patch.set_facecolor('white')
        ax.tick_params(axis='x', rotation=30, labelsize=7)
        ax.tick_params(axis='y', labelsize=7)
        ax.spines['top'].set_visible(False)
        ax.spines['right'].set_visible(False)
        for bar in ax.patches:
            h = bar.get_height()
            if h > 0:
                ax.text(bar.get_x() + bar.get_width()/2., h,
                        f'{h:,.0f}', ha='center', va='bottom', fontsize=6)
        buf = BytesIO()
        plt.savefig(buf, format='png', dpi=150, bbox_inches='tight')
        plt.clf()
        buf.seek(0)
        return buf

    def make_pie_chart(labels, values, title, figsize=(4, 3)):
        PALETTE = ['#1565C0','#FFC107','#E65100','#2E7D32','#6A1B9A','#C62828','#00695C']
        fig, ax = plt.subplots(figsize=figsize)
        wedges, texts, autotexts = ax.pie(
            values, labels=None, autopct='%1.1f%%',
            colors=PALETTE[:len(values)], startangle=90,
            wedgeprops={'edgecolor': 'white', 'linewidth': 1.5}
        )
        for at in autotexts:
            at.set_fontsize(7)
        ax.legend(labels, loc='lower center', bbox_to_anchor=(0.5, -0.2),
                  ncol=2, fontsize=7, frameon=False)
        ax.set_title(title, fontsize=10, fontweight='bold', color='#1a1a2e')
        buf = BytesIO()
        plt.savefig(buf, format='png', dpi=150, bbox_inches='tight')
        plt.clf()
        buf.seek(0)
        return buf

    def chart_image(maker, *args, width=16*cm, height=6*cm, **kwargs):
        """Build a chart image, or return None if charts are unavailable."""
        if plt is None:
            return None
        try:
            return Image(maker(*args, **kwargs), width=width, height=height)
        except Exception as e:
            print(f'[PDF] Skipped chart: {e}')
            return None

    # ── Data ──────────────────────────────────────────────
    period  = request.args.get('period', 'weekly')
    now     = datetime.now(timezone.utc)
    days    = 7 if period == 'weekly' else 30 if period == 'monthly' else 365
    fmt_key = '%a %d' if period == 'weekly' else '%d %b' if period == 'monthly' else '%b %Y'
    start   = now - timedelta(days=days)
    orders  = Order.query.filter(Order.order_date >= start).all()

    total_revenue = sum(to_ugx(o.total) for o in orders)
    paid_revenue  = sum(to_ugx(o.total) for o in orders if o.payment_status == 'Paid')
    total_orders  = len(orders)
    avg_order     = round(total_revenue / total_orders, 2) if total_orders else 0

    all_labels      = [(start + timedelta(days=i)).strftime(fmt_key) for i in range(days+1)]
    revenue_by_date = defaultdict(float)
    orders_by_date  = defaultdict(int)
    for o in orders:
        key = o.order_date.strftime(fmt_key)
        revenue_by_date[key] += to_ugx(o.total)
        orders_by_date[key]  += 1
    rev_values = [round(revenue_by_date.get(l, 0), 0) for l in all_labels]
    ord_values = [orders_by_date.get(l, 0) for l in all_labels]

    product_qty     = defaultdict(int)
    product_revenue = defaultdict(float)
    product_names   = {}
    for o in orders:
        for item in o.items:
            product_qty[item.product_id]     += item.quantity
            product_revenue[item.product_id] += to_ugx(item.price * item.quantity)
            product_names[item.product_id]    = item.product.name
    top = sorted([{'name': product_names[p], 'qty': product_qty[p],
                   'rev': product_revenue[p]} for p in product_qty],
                 key=lambda x: x['qty'], reverse=True)[:8]

    status_counts  = defaultdict(int)
    payment_counts = defaultdict(int)
    for o in orders:
        status_counts[o.status]          += 1
        payment_counts[o.payment_method] += 1

    # ── PDF styles ────────────────────────────────────────
    PRIMARY  = colors.HexColor('#1565C0')
    LIGHT_BG = colors.HexColor('#EEF2FF')
    DARK     = colors.HexColor('#1a1a2e')
    MUTED    = colors.HexColor('#888888')

    title_style   = ParagraphStyle('T', fontSize=24, fontName='Helvetica-Bold',
                                   textColor=PRIMARY, spaceAfter=6, alignment=TA_CENTER)
    sub_style     = ParagraphStyle('S', fontSize=11, textColor=MUTED,
                                   spaceAfter=6, alignment=TA_CENTER)
    heading_style = ParagraphStyle('H', fontSize=13, fontName='Helvetica-Bold',
                                   textColor=DARK, spaceBefore=14, spaceAfter=6)

    buffer = BytesIO()
    doc    = SimpleDocTemplate(buffer, pagesize=A4,
                               topMargin=1.5*cm, bottomMargin=1.5*cm,
                               leftMargin=2*cm, rightMargin=2*cm)
    story  = []

    # ── Title ─────────────────────────────────────────────
    story.append(Spacer(1, 1*cm))
    story.append(Paragraph('JOBBY UNIQUE STORE', title_style))
    story.append(Spacer(1, 0.3*cm))
    story.append(Paragraph('Sales &amp; Operations Report', sub_style))
    story.append(Paragraph(
        f'Period: <b>{period.capitalize()}</b> &nbsp;&nbsp;|&nbsp;&nbsp; '
        f'Generated: <b>{now.strftime("%d %B %Y, %H:%M")}</b>', sub_style))
    story.append(Spacer(1, 1*cm))
    story.append(HRFlowable(width='100%', thickness=2, color=PRIMARY, spaceAfter=14))

    # ── Executive Summary ─────────────────────────────────
    story.append(Paragraph('Executive Summary', heading_style))
    summary_data = [
        ['Total Orders', 'Total Revenue', 'Paid Revenue', 'Avg Order Value'],
        [f'{total_orders:,}', f'UGX {total_revenue:,.0f}',
         f'UGX {paid_revenue:,.0f}', f'UGX {avg_order:,.0f}'],
    ]
    sum_tbl = Table(summary_data, colWidths=[4.2*cm]*4)
    sum_tbl.setStyle(TableStyle([
        ('BACKGROUND',  (0,0), (-1,0), PRIMARY),
        ('TEXTCOLOR',   (0,0), (-1,0), colors.white),
        ('FONTNAME',    (0,0), (-1,0), 'Helvetica-Bold'),
        ('FONTSIZE',    (0,0), (-1,0), 9),
        ('BACKGROUND',  (0,1), (-1,1), LIGHT_BG),
        ('FONTNAME',    (0,1), (-1,1), 'Helvetica-Bold'),
        ('FONTSIZE',    (0,1), (-1,1), 11),
        ('TEXTCOLOR',   (0,1), (-1,1), PRIMARY),
        ('ALIGN',       (0,0), (-1,-1), 'CENTER'),
        ('VALIGN',      (0,0), (-1,-1), 'MIDDLE'),
        ('PADDING',     (0,0), (-1,-1), 10),
        ('GRID',        (0,0), (-1,-1), 0.5, colors.white),
    ]))
    story.append(sum_tbl)
    story.append(Spacer(1, 1*cm))

    # ── Revenue chart ─────────────────────────────────────
    chart = (chart_image(make_bar_chart, all_labels, rev_values, '#1565C0',
                         height=6*cm)
             if any(v > 0 for v in rev_values) else None)
    if chart is not None:
        story.append(Paragraph('Revenue Over Time (UGX)', heading_style))
        story.append(chart)
        story.append(Spacer(1, 1*cm))

    # ── Orders chart ──────────────────────────────────────
    chart = (chart_image(make_bar_chart, all_labels, ord_values, '#2E7D32',
                         figsize=(7, 2), height=5*cm)
             if any(v > 0 for v in ord_values) else None)
    if chart is not None:
        story.append(Paragraph('Number of Orders Over Time', heading_style))
        story.append(chart)
        story.append(Spacer(1, 1*cm))

    # ── Pie charts ────────────────────────────────────────
    if status_counts or payment_counts:
        pie_cells = []
        if status_counts:
            img = chart_image(make_pie_chart, list(status_counts.keys()),
                              list(status_counts.values()), 'Order Status',
                              width=8*cm, height=6*cm)
            if img is not None:
                pie_cells.append(img)
        if payment_counts:
            img = chart_image(make_pie_chart, list(payment_counts.keys()),
                              list(payment_counts.values()), 'Payment Methods',
                              width=8*cm, height=6*cm)
            if img is not None:
                pie_cells.append(img)
        if pie_cells:
            story.append(Paragraph('Order Analytics', heading_style))
            pie_tbl = Table([pie_cells])
            pie_tbl.setStyle(TableStyle([
                ('ALIGN',  (0,0), (-1,-1), 'CENTER'),
                ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
            ]))
            story.append(pie_tbl)
            story.append(Spacer(1, 0.3*cm))

    # ── Top products ──────────────────────────────────────
    if top:
        story.append(Paragraph('Top Selling Products', heading_style))
        chart = chart_image(make_bar_chart, [p['name'][:20] for p in top],
                            [p['qty'] for p in top], '#E65100', height=6*cm)
        if chart is not None:
            story.append(chart)
        prod_data = [['Rank', 'Product', 'Units Sold', 'Revenue (UGX)']]
        for i, p in enumerate(top, 1):
            prod_data.append([str(i), p['name'], f"{p['qty']:,}", f"{p['rev']:,.0f}"])
        prod_tbl = Table(prod_data, colWidths=[1.5*cm, 9*cm, 3*cm, 4*cm])
        prod_tbl.setStyle(TableStyle([
            ('BACKGROUND',     (0,0), (-1,0), PRIMARY),
            ('TEXTCOLOR',      (0,0), (-1,0), colors.white),
            ('FONTNAME',       (0,0), (-1,0), 'Helvetica-Bold'),
            ('FONTSIZE',       (0,0), (-1,-1), 9),
            ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, LIGHT_BG]),
            ('GRID',           (0,0), (-1,-1), 0.5, colors.HexColor('#DDDDDD')),
            ('ALIGN',          (2,0), (-1,-1), 'RIGHT'),
            ('PADDING',        (0,0), (-1,-1), 6),
        ]))
        story.append(Spacer(1, 0.3*cm))
        story.append(prod_tbl)
        story.append(Spacer(1, 0.3*cm))

    # ── Orders table ──────────────────────────────────────
    story.append(Paragraph('Orders in Period', heading_style))
    recent = sorted(orders, key=lambda x: x.order_date, reverse=True)[:20]
    if recent:
        order_data = [['#', 'Customer', 'Date', 'Total (UGX)', 'Payment', 'Status']]
        for o in recent:
            order_data.append([
                f'#{o.id}', o.user.username,
                o.order_date.strftime('%d %b %Y'),
                f"{to_ugx(o.total):,.0f}",
                o.payment_method, o.status
            ])
        ord_tbl = Table(order_data,
                        colWidths=[1.5*cm, 3.5*cm, 2.8*cm, 3.5*cm, 3.2*cm, 2.5*cm])
        ord_tbl.setStyle(TableStyle([
            ('BACKGROUND',     (0,0), (-1,0), PRIMARY),
            ('TEXTCOLOR',      (0,0), (-1,0), colors.white),
            ('FONTNAME',       (0,0), (-1,0), 'Helvetica-Bold'),
            ('FONTSIZE',       (0,0), (-1,-1), 8),
            ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, LIGHT_BG]),
            ('GRID',           (0,0), (-1,-1), 0.5, colors.HexColor('#DDDDDD')),
            ('ALIGN',          (3,0), (3,-1), 'RIGHT'),
            ('PADDING',        (0,0), (-1,-1), 5),
        ]))
        story.append(ord_tbl)
        story.append(Spacer(1, 0.3*cm))

    # ── Activity log ──────────────────────────────────────
    recent_activity = ActivityLog.query.order_by(
        ActivityLog.created_at.desc()).limit(30).all()
    if recent_activity:
        story.append(Paragraph('Recent System Activity', heading_style))
        act_data = [['Time', 'User', 'Action', 'Detail', 'IP']]
        for a in recent_activity:
            act_data.append([
                a.created_at.strftime('%d %b %Y, %H:%M'),
                (a.user.username[:20] + '…') if a.user and len(a.user.username) > 20 else (a.user.username if a.user else 'System'),
                a.action,
                (a.detail or '')[:55],
                a.ip_address or ''
            ])
        act_tbl = Table(act_data,
                        colWidths=[3.5*cm, 2.5*cm, 2.8*cm, 6*cm, 1.7*cm])
        act_tbl.setStyle(TableStyle([
            ('BACKGROUND',     (0,0), (-1,0), PRIMARY),
            ('TEXTCOLOR',      (0,0), (-1,0), colors.white),
            ('FONTNAME',       (0,0), (-1,0), 'Helvetica-Bold'),
            ('FONTSIZE',       (0,0), (-1,-1), 7.5),
            ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, LIGHT_BG]),
            ('GRID',           (0,0), (-1,-1), 0.5, colors.HexColor('#DDDDDD')),
            ('PADDING',        (0,0), (-1,-1), 4),
            ('VALIGN',         (0,0), (-1,-1), 'MIDDLE'),
        ]))
        story.append(act_tbl)

    # ── Footer ────────────────────────────────────────────
    story.append(Spacer(1, 0.5*cm))
    story.append(HRFlowable(width='100%', thickness=1, color=MUTED))
    story.append(Paragraph(
        f'© {now.year} Jobby Unique Store — Confidential Report | '
        f'Generated {now.strftime("%d %B %Y")}',
        ParagraphStyle('footer', fontSize=7, textColor=MUTED,
                       alignment=TA_CENTER, spaceBefore=4)))

    doc.build(story)
    buffer.seek(0)
    return send_file(buffer, as_attachment=True,
                     download_name=f'jobby_report_{period}_{now.strftime("%Y%m%d")}.pdf',
                     mimetype='application/pdf')

#  ADMIN — Store Settings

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

#  ERROR HANDLERS

@app.errorhandler(403)
def forbidden(e):
    return render_template('403.html'), 403

@app.errorhandler(404)
def not_found(e):
    return render_template('404.html'), 404

@app.errorhandler(500)
def server_error(e):
    return render_template('500.html'), 500

@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    wants_json = (
        request.is_json
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or request.accept_mimetypes.best == 'application/json'
    )
    if wants_json:
        return jsonify({
            'error': 'csrf',
            'message': 'Security token expired or invalid. Please refresh and try again.'
        }), 400
    flash('Security token expired or invalid. Please try again.', 'danger')
    target = request.referrer if is_safe_redirect_target(request.referrer) else url_for('index')
    return redirect(target)

#  DATABASE INIT & ENTRY POINT

if os.environ.get('SKIP_DB_INIT') != '1':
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
    debug_mode = os.environ.get('FLASK_DEBUG', '').lower() in ('1', 'true', 'yes', 'on')
    # Opt-in local HTTPS for port forwarders / browsers that insist on TLS.
    # Left off by default so http://localhost:5000 keeps working as before.
    https_mode = os.environ.get('FLASK_HTTPS', '').lower() in ('1', 'true', 'yes', 'on')
    # Bind to all interfaces only when explicitly asked (e.g. demoing on a phone).
    host = os.environ.get('FLASK_HOST', '127.0.0.1')
    app.run(host=host, debug=debug_mode, ssl_context='adhoc' if https_mode else None)
