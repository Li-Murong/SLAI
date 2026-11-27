const staff = location.pathname.startsWith("/staff/");
const portal = staff ? "staff" : "resident";
const $ = selector => document.querySelector(selector);
if (staff) {
  document.body.classList.add("staff-login");
  document.title = "SLAI · 员工登录";
  $("#story-eyebrow").textContent = "GOOD SERVICE STARTS WITH YOU";
  $("#story-title").innerHTML = "把每一份安心，<br>交给专业的人。";
  $("#story-description").innerHTML = "有序协作，用心响应。<br>让每一次维修服务，都有始有终。";
  $("#portal-label").textContent = "员工工作入口";
  $("#login-title").textContent = "很高兴，与你共事。";
  $("#login-subtitle").textContent = "管理员与维修人员，请使用员工账号登录。";
  $("#username-label").textContent = "员工账号";
  $("#submit-label").textContent = "登录员工工作台";
  $("#other-portal-copy").textContent = "你是公寓住户？";
  $("#other-portal-link").textContent = "前往住户入口 →";
  $("#other-portal-link").href = "/resident/login";
} else document.title = "SLAI · 住户登录";

$("#toggle-password").onclick = () => {
  const hidden = $("#password").type === "password";
  $("#password").type = hidden ? "text" : "password";
  $("#toggle-password").textContent = hidden ? "隐藏" : "显示";
  $("#toggle-password").setAttribute("aria-label", hidden ? "隐藏密码" : "显示密码");
};
$("#login-form").onsubmit = async event => {
  event.preventDefault();
  const submit = $("#login-submit");
  submit.disabled = true;
  $("#login-error").textContent = "";
  $("#submit-label").textContent = "正在登录…";
  try {
    const response = await fetch(`/${portal}/api/login`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({username: $("#username").value, password: $("#password").value}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "暂时无法登录，请重试");
    $("#password").value = "";
    location.replace(data.user.home);
  } catch (error) {
    $("#login-error").textContent = error instanceof TypeError ? "暂时无法连接服务，请稍后重试。" : error.message;
    submit.disabled = false;
    $("#submit-label").textContent = staff ? "登录员工工作台" : "登录住户端";
  }
};
