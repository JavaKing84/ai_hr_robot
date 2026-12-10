{{ supervisor_title }}，{{ position_title }}：收到 {{ received_count }} 份，通过 {{ passed_count }} 份。简历包 {{ package_name }}{% if mail_live %} 已发您邮箱{% if feishu_live %}，群里也发了一份{% endif %}{% elif feishu_live %} 已发到本群（演练模式：邮箱副本只存档，未真实投递）{% else %} 已生成本地存档（演练模式：IM 与邮箱都没有真实投递）{% endif %}。

{% for c in candidates -%}
{{ loop.index }}. {{ c.name }} {{ c.score }} 分｜{{ c.education_level }}·{{ c.school }}·{{ c.years_experience }} 年
{% endfor %}
{% if review -%}
另有 {{ review|length }} 人硬性条件存疑、已转人工复核（不计入上面的通过人数）：
{% for c in review -%}
· {{ c.name }}｜{{ c.dimension }}：{{ c.reason }}
{% endfor -%}
{% endif -%}
{% if rejected_count -%}
本轮另有 {{ rejected_count }} 人未通过筛选，名单与原因见压缩包内「00-筛选说明.md」；觉得判错了让 HR 捞回来即可。
{% endif -%}
回复「通知张三、李四，下周三下午两点」即可安排面试。
