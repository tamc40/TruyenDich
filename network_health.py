"""Bounded TLS diagnostics with certificate verification kept enabled."""
import ssl
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit
import requests


class TLSSetupError(RuntimeError):pass


def tls_ready():
    try:
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if context.verify_mode!=ssl.CERT_REQUIRED or not context.check_hostname:
            raise TLSSetupError('Cấu hình HTTPS không xác minh chứng chỉ; cần cài lại bản đầy đủ.')
        import certifi
        bundle=Path(certifi.where())
        if not bundle.is_file():raise FileNotFoundError(str(bundle))
        context.load_verify_locations(cafile=str(bundle))
        return {'status':'ok','stage':'tls','message':'SSL và chứng chỉ HTTPS sẵn sàng; xác minh chứng chỉ đang bật.'}
    except (OSError,ssl.SSLError) as exc:
        raise TLSSetupError('Bản cài thiếu hoặc hỏng tệp SSL/chứng chỉ HTTPS. Hãy cài lại bản đầy đủ; ảnh đã lưu vẫn đọc được.') from exc


def connection_check(url=None):
    from version import APP_VERSION
    checks=[];result={'ok':False,'version':APP_VERSION,'checks':checks}
    try:checks.append(tls_ready())
    except TLSSetupError as exc:
        checks.append({'status':'error','stage':'tls','code':'tls_setup','message':str(exc)});return result
    if not url:
        result['ok']=True;return result
    parsed=urlsplit(url.strip())
    if parsed.scheme not in ('https','http') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Hãy nhập một link http/https hợp lệ, không kèm tài khoản hoặc mật khẩu.')
    public=urlunsplit((parsed.scheme,parsed.netloc,parsed.path,'',''))
    # A connection check reads headers only. It never downloads comic images.
    try:
        with requests.Session() as session:
            session.headers['User-Agent']='TruyenDich-Connection-Check/1.9.9.7'
            with session.get(url.strip(),stream=True,timeout=(8,12)) as response:
                code=response.status_code
                status='ok' if 200<=code<400 else 'error'
                message=('Kết nối được, HTTP '+str(code)+'.' if status=='ok' else
                         'Trang yêu cầu xác thực hoặc giới hạn truy cập, HTTP '+str(code)+'.' if code in (401,403,429,509) else 'Trang trả lỗi HTTP '+str(code)+'.')
                checks.append({'status':status,'stage':'website','url':public,'http_status':code,'message':message})
    except requests.exceptions.SSLError:
        checks.append({'status':'error','stage':'website','code':'certificate','url':public,'message':'Chứng chỉ HTTPS không hợp lệ hoặc không được tin cậy. Không tải nội dung từ kết nối này.'})
    except requests.exceptions.Timeout:
        checks.append({'status':'error','stage':'website','code':'timeout','url':public,'message':'Trang phản hồi quá lâu. Kiểm tra kết nối hoặc thử lại sau.'})
    except requests.exceptions.RequestException:
        checks.append({'status':'error','stage':'website','code':'connection','url':public,'message':'Không kết nối được trang. Kiểm tra mạng và địa chỉ trang.'})
    result['ok']=all(c['status']=='ok' for c in checks)
    return result
