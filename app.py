import streamlit as st
from google import genai  # 최신 SDK v1 방식
import os
import sqlite3
import datetime
import re
import pandas as pd
import time
from PIL import Image
from fpdf import FPDF
import requests
import streamlit.components.v1 as components
import hmac

# 크레딧·리워드 검증 서버 (2026-12-14 새로 배포한 Render 서버. 옛 서버는 Upstash DB 소실로 503)
VERIFY_SERVER = "https://pet-longevity-verify-server.onrender.com"

device_id = st.query_params.get("device_id", "unknown")

def check_admin(pw: str) -> bool:
    expected = st.secrets.get("ADMIN_PASSWORD", "")
    # secrets에 값이 없거나 입력이 비어 있으면 항상 False
    if not expected or not pw:
        return False
    return hmac.compare_digest(pw.encode(), expected.encode())

def get_balance(device_id: str) -> int:
    try:
        res = requests.get(f"{VERIFY_SERVER}/credits/{device_id}", timeout=5,headers={"ngrok-skip-browser-warning": "true"},)
        return res.json()["balance"]
    except Exception:
        return 0  # 서버 통신 실패 시 안전하게 0으로 처리 (분석 막힘)
    
def consume_credit(device_id: str):
    try:
        requests.post(f"{VERIFY_SERVER}/consume", json={"deviceId": device_id}, timeout=5,headers={"ngrok-skip-browser-warning": "true"},)
    except Exception:
        pass

def show_paywall():
    st.warning("무료 분석을 모두 사용했어요. 분석 횟수를 충전하고 계속 이용하시겠어요?")
    components.html(
        """
        <script>
        window.top.postMessage({ type: 'SHOW_PAYWALL' }, '*');
        </script>
        """,
        height=0,
    )
    
# 구글 공식 시트 연동 라이브러리
import gspread

# [필수] 1순위: 페이지 설정을 가장 먼저 실행해야 에러가 나지 않습니다.
st.set_page_config(page_title="Pet Longevity AI", layout="wide")

# --- 상단 본문 제목 스타일 ---
# 앱인토스 심사 반려: 320~430px 폭에서 제목 'AI 수의사 노화 건강 리포트'의 '트'가 다음 줄로 넘어감.
# 화면 폭에 맞춰 글자 크기를 줄이고(clamp) 줄바꿈을 막아, 모든 폭에서 한 줄로 보이게 합니다.
APP_TITLE = "🐶 AI 수의사 노화 건강 리포트"
APP_TITLE_STYLE = """
<style>
/* build: 2026-12-15 · 제목 한 줄 + 크레딧 서버 교체 */
/* Streamlit 기본 h2 규칙(.stMarkdown h2 등)보다 우선하도록 지정자를 올리고 !important를 붙입니다. */
[data-testid="stMarkdownContainer"] h2.pet-app-title,
[data-testid="stMarkdown"] h2.pet-app-title,
.stMarkdown h2.pet-app-title,
h2.pet-app-title {
    font-size: clamp(15px, 5.6vw, 26px) !important;
    font-weight: 700 !important;
    letter-spacing: -0.02em !important;
    line-height: 1.35 !important;
    white-space: nowrap !important;
    word-break: keep-all !important;
    overflow-wrap: normal !important;
    overflow: visible !important;
    margin: 0.1rem 0 0.9rem !important;
    padding: 0 !important;
    color: #0f2e1d;
}
</style>
"""
st.markdown(APP_TITLE_STYLE, unsafe_allow_html=True)

# --- 1. 시스템 초기화 및 모델 캐싱 ---
def init_system():
    for path in ["dataset/multi_view", "reports", "database_images"]:
        os.makedirs(path, exist_ok=True)
    
    conn = sqlite3.connect('pet_analysis.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS analysis_logs
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, breed TEXT, bcs INTEGER, pace REAL, reason TEXT, date TEXT)''')
    conn.commit()
    conn.close()

@st.cache_resource
def get_ai_client():
    try:
        api_key = st.secrets["GEMINI_API_KEY"]
        # 최신 SDK는 Client 객체를 사용합니다.
        client = genai.Client(api_key=api_key)
        return client
    except Exception as e:
        st.error(f"모델 로드 중 오류 발생: {e}")
        return None

# 시스템 초기화 및 클라이언트 로드
init_system()
client = get_ai_client()

# --- 한국 시간(KST) 설정 ---
def get_kst_now():
    kst = datetime.timezone(datetime.timedelta(hours=9))
    return datetime.datetime.now(kst)

# --- 마크다운/불필요 기호 정리 함수 ---
def clean_markdown_text(text: str) -> str:
    """
    AI 응답 텍스트에서 마크다운 문법과 불필요한 기호를 제거해서
    PDF에 '** 나 #' 같은 깨진 텍스트가 남지 않도록 정리합니다.
    """
    if not text:
        return ""

    t = text

    # 1) 코드블록(```...```) 통째로 제거
    t = re.sub(r"```.*?```", "", t, flags=re.DOTALL)

    # 2) 인라인 코드 백틱 제거 (`word` -> word)
    t = re.sub(r"`([^`]*)`", r"\1", t)

    # 3) 마크다운 헤더 (#, ##, ### ...) 줄 앞의 기호 제거
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.MULTILINE)

    # 4) 굵게/기울임 (**word**, *word*, __word__, _word_) -> word
    t = re.sub(r"(\*\*|__)(.*?)\1", r"\2", t)
    t = re.sub(r"(\*|_)(.*?)\1", r"\2", t)

    # 5) 리스트 기호 (-, *, +로 시작하는 불릿) 제거
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.MULTILINE)

    # 6) 마크다운 링크 [text](url) -> text
    t = re.sub(r"\[([^\]]+)\]\((?:[^)]+)\)", r"\1", t)

    # 7) 남은 잔여 특수기호(#, *, _, ~, >) 정리
    t = re.sub(r"[#*_~>]+", "", t)

    # 8) 과도한 공백/빈 줄 정리
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)

    return t.strip()


# --- PDF 생성 로직 ---
class PetReportPDF(FPDF):
    def header(self):
        header_img = "card_bg2.png"
        if os.path.exists(header_img):
            self.image(header_img, x=10, y=10, w=190)
            self.ln(50)
        else:
            self.set_font('Helvetica', 'B', 20)
            self.cell(0, 15, 'Pet Health Report', ln=True, align='C')
            self.ln(5)


def create_pdf_report(breed, bcs, pace, reason):
    try:
        pdf = PetReportPDF()
        pdf.set_auto_page_break(auto=False, margin=0)

        # 서버에 나눔고딕 폰트가 있는지 확인
        font_path = "NanumGothicBold.ttf"
        if os.path.exists(font_path):
            pdf.add_font('NanumGothic', 'B', font_path, uni=True)
            pdf.set_font('NanumGothic', 'B', 10)
        else:
            pdf.set_font('Helvetica', 'B', 10)

        pdf.add_page()
        pdf.ln(5)

        table_width = 160
        start_x = (210 - table_width) / 2
        data = [
            ['분석 대상 견종', f'{breed}'],
            ['체형 점수 (BCS)', f'{bcs} / 9 점'],
            ['예상 노화 속도', f'{pace} 배속'],
            ['분석 일시', get_kst_now().strftime('%Y-%m-%d %H:%M')]
        ]

        for row in data:
            pdf.set_x(start_x)
            pdf.set_fill_color(245, 245, 245)
            pdf.cell(50, 8, row[0], border=1, fill=True)
            pdf.cell(110, 8, row[1], border=1, ln=True, align='C')

        pdf.ln(8)
        pdf.set_x(start_x)
        pdf.set_font(pdf.font_family, 'B', 14)
        pdf.set_text_color(0, 51, 102)
        pdf.cell(0, 8, '[ AI 수의사 분석 리포트 ]', ln=True)
        pdf.ln(2)

        # 변경 지점: 정규식 기반 마크다운 정리 함수 사용
        clean_reason = clean_markdown_text(reason)

        pdf.set_font(pdf.font_family, 'B', 9)
        pdf.set_text_color(60, 60, 60)
        pdf.set_x(start_x)
        pdf.multi_cell(table_width, 5.5, clean_reason, border=0, align='L')

        pdf.set_y(260)
        pdf.set_text_color(200, 0, 0)
        pdf.cell(0, 8, '초정밀 분석 요청: bslee@yahoo.com', align='C', ln=True)

        report_path = f"reports/Report_{get_kst_now().strftime('%Y%m%d%H%M')}.pdf"
        pdf.output(report_path)
        return report_path
    except Exception as e:
        st.error(f"PDF 생성 오류: {e}")
        return None


# --- 3. AI 분석 로직 (재시도 및 에러 처리) ---
def analyze_pet_with_retry(client, side_img_path, top_img_path, breed_name, max_retries=3):
    if client is None:
        return {"bcs": 5, "reason": "AI 클라이언트 로드 실패."}

    try:
        side_img = Image.open(side_img_path)
        top_img = Image.open(top_img_path)
        
        prompt = f"""
        당신은 20년 경력의 베테랑 수의사입니다. {breed_name}의 옆모습과 윗모습 사진을 정밀 분석하세요.
        반드시 한국어로 '점수'와 '소견'을 구분하여 상세하게 작성하세요.
        형식:
        점수: [숫자]
        소견: [상세 내용]
        """

        for i in range(max_retries):
            try:
                response = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=[prompt, side_img, top_img]
                )
                res_text = response.text.strip()
                
                bcs_val = 5
                score_match = re.search(r'점수:\s*(\d)', res_text)
                if score_match:
                    bcs_val = int(score_match.group(1))
                
                clean_reason = res_text.split("소견:")[1].strip() if "소견:" in res_text else res_text
                return {"bcs": bcs_val, "reason": clean_reason}

            except Exception as e:
                if "429" in str(e):
                    time.sleep((i + 1) * 3)
                    continue
                raise e
    except Exception as e:
        return {"bcs": 5, "reason": f"분석 중 오류 발생: {str(e)[:100]}"}
    
    return {"bcs": 5, "reason": "분석 실패 (할당량 초과 등)"}

def calculate_pace_of_aging(bcs, breed):
    pace = 1.0 + (abs(5-bcs) * 0.15)
    if breed == "리트리버": pace *= 1.15
    return round(pace, 2)

# --- 4. Streamlit UI 구성 ---
with st.sidebar:
    st.title("MisaTech AI")
    selected_breed = st.selectbox("대상 견종", ["리트리버", "말티즈", "푸들", "포메라니안", "킹 찰스 스패니얼", "저먼 쉐퍼드"])
    admin_pass = st.text_input("관리자 비번", type="password")
    is_admin = check_admin(admin_pass)

# 메인 상단 중앙 이미지 배치 로직 (버전 호환성 확보)
img_col1, img_col2, img_col3 = st.columns([1, 2, 1])
with img_col2:
    main_image_path = "main_logo1.jpg" 
    if os.path.exists(main_image_path):
        try:
            st.image(main_image_path, use_container_width=True)
        except TypeError:
            st.image(main_image_path, use_column_width=True)
    else:
        st.caption("상단 이미지를 불러올 수 없습니다. 파일 경로를 확인해 주세요.")

# --- [디자인 개선] 얼리버드 사전예약 영역 (연한 배경색 박스 적용) ---
# 컨테이너를 생성하여 내부 요소들을 묶고 은은한 배경색과 테두리 효과를 줍니다.
#with st.container():
#    st.markdown(
#        """
#        <div style="background-color: #f0f4f8; padding: 20px; border-radius: 10px; border: 1px solid #d9e2ec; margin-bottom: 20px;">
#            <h4 style="text-align: center; margin-top: 0px; margin-bottom: 15px; color: #102a43;">
#                🚀 Pet Longevity AI 얼리버드 사전예약 신청
#            </h4>
#            <p style="text-align: center; font-size: 13px; color: #627d98; margin-top: -10px; margin-bottom: 15px;">
#                정식 출시 전 사전예약 하시고 혜택과 알림을 먼저 받아보세요!
#            </p>
#        </div>
#        """, 
#        unsafe_allow_html=True
#    )
    
    # 입력 필드들을 배경 아래에 깔끔하게 나열하기 위해 내부 컬럼 구성
#    reserve_col1, reserve_col2, reserve_col3 = st.columns([2, 1.5, 1])

#    with reserve_col1:
#        user_email = st.text_input("이메일 주소 입력", placeholder="example@email.com", label_visibility="collapsed", key="reserve_email")
#    with reserve_col2:
#        reserved_breed = st.selectbox("반려견 견종 선택", ["리트리버", "말티즈", "푸들", "포메라니안", "킹 찰스 스패니얼", "저먼 쉐퍼드", "기타"], label_visibility="collapsed", key="reserve_breed")
#    with reserve_col3:
#        submit_reservation = st.button("🎁 얼리버드 사전예약", use_container_width=True, type="primary", key="reserve_btn")

#    if submit_reservation:
#        if not user_email or "@" not in user_email:
#            st.warning("올바른 이메일 주소를 입력해 주세요.")
#        else:
#            try:
#                # 1. Streamlit Secrets에서 구글 서비스 계정 자격 증명서 로드
#                credentials = {
#                    "type": st.secrets["connections"]["gsheets"]["type"],
#                    "project_id": st.secrets["connections"]["gsheets"]["project_id"],
#                    "private_key_id": st.secrets["connections"]["gsheets"]["private_key_id"],
#                    "private_key": st.secrets["connections"]["gsheets"]["private_key"],
#                    "client_email": st.secrets["connections"]["gsheets"]["client_email"],
#                    "client_id": st.secrets["connections"]["gsheets"]["client_id"],
#                    "auth_uri": st.secrets["connections"]["gsheets"]["auth_uri"],
#                    "token_uri": st.secrets["connections"]["gsheets"]["token_uri"],
#                    "auth_provider_x509_cert_url": st.secrets["connections"]["gsheets"]["auth_provider_x509_cert_url"],
#                    "client_x509_cert_url": st.secrets["connections"]["gsheets"]["client_x509_cert_url"]
#                }
                
#                # 2. 구글 시트 인증 및 연결 실행
#                gc = gspread.service_account_from_dict(credentials)
#                spreadsheet_url = st.secrets["connections"]["gsheets"]["spreadsheet"]
#                sh = gc.open_by_url(spreadsheet_url)
#                worksheet = sh.worksheet("시트1")
                
#                # 3. 새로운 데이터 행(Row) 추가
#                current_time = get_kst_now().strftime('%Y-%m-%d %H:%M:%S')
#                worksheet.append_row([user_email, reserved_breed, current_time])
                
#                st.success("🎉 얼리버드 사전예약이 완료되었습니다!")
#            except Exception as e:
#                st.error(f"구글 시트 저장 실패. Secrets의 구글 자격증명 설정을 확인해 주세요. 에러: {e}")

st.markdown("<br>", unsafe_allow_html=True)

# 탭 메뉴 구성
tabs = st.tabs(["🔍 정밀 분석 및 PDF", "📊 데이터 센터"])

with tabs[0]:
    # st.header는 기본 h2(약 2.1rem)라 좁은 화면에서 두 줄로 넘어가므로, 한 줄 전용 제목으로 그립니다.
    st.markdown(f'<h2 class="pet-app-title">{APP_TITLE}</h2>', unsafe_allow_html=True)
    c1, c2 = st.columns(2)
    with c1: side_f = st.file_uploader("옆모습 업로드", type=['jpg', 'png'], key="side")
    with c2: top_f = st.file_uploader("윗모습 업로드", type=['jpg', 'png'], key="top")
    
    if st.button("🧠 분석 실행", use_container_width=True, type="primary", key="analyze_btn"):
        if side_f and top_f:
            if not is_admin:
                balance = get_balance(device_id)
                
                if balance <= 0:
                    show_paywall()
                    st.stop()
        
                t_stamp = get_kst_now().strftime("%Y%m%d_%H%M%S")
                s_p, t_p = f"database_images/{t_stamp}_s.png", f"database_images/{t_stamp}_t.png"
                with open(s_p, "wb") as f: f.write(side_f.getbuffer())
                with open(t_p, "wb") as f: f.write(top_f.getbuffer())
        
                with st.spinner("AI 수의사가 사진을 정밀 분석 중입니다..."):
                    res = analyze_pet_with_retry(client, s_p, t_p, selected_breed)
                    pace = calculate_pace_of_aging(res["bcs"], selected_breed)
        
                    st.info(f"**[분석 결과]**\n\n{res['reason']}")
        
                    pdf_p = create_pdf_report(selected_breed, res["bcs"], pace, res["reason"])
        
                    if pdf_p:
                        with open(pdf_p, "rb") as f:
                            st.download_button("📄 PDF 건강리포트 다운로드", f, file_name=f"Report_{selected_breed}.pdf", use_container_width=True)
                        if not is_admin:
                            consume_credit(device_id)
                            
        
                        # 로그 기록
                        try:
                            conn = sqlite3.connect('pet_analysis.db')
                            conn.cursor().execute("INSERT INTO analysis_logs (breed, bcs, pace, reason, date) VALUES (?,?,?,?,?)",
                                                 (selected_breed, res["bcs"], pace, res["reason"], get_kst_now().strftime('%Y-%m-%d %H:%M')))
                            conn.commit()
                            conn.close()
                        except: pass
            else:
                st.warning("사진을 모두 업로드해주세요.")

if is_admin:
    with tabs[1]:
        st.subheader("📊 분석 로그")
        try:
            conn = sqlite3.connect('pet_analysis.db')
            df = pd.read_sql_query("SELECT * FROM analysis_logs ORDER BY id DESC", conn)
            st.dataframe(df, use_container_width=True)
            conn.close()
        except:
            st.write("아직 기록된 로그가 없습니다.")

st.divider()
st.caption("문의: bslee@yahoo.com")
