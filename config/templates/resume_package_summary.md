# 简历筛选包 · {{ position_title }}

- 公司：{{ company_name }}
- 部门：{{ department }}
- 主管：{{ supervisor_name }}
- 生成时间：{{ generated_at }}
- 本轮收到简历：{{ received_count }} 份；通过筛选：{{ passed_count }} 份
- 筛选规则版本：{{ rule_version }}（阈值 {{ threshold }}）

回复方式：直接回复本邮件即可，例如「请通知张三、李四，下周三下午 14:00 来公司面试」。

## 通过筛选的候选人

{% for c in candidates -%}
### {{ loop.index }}. {{ c.name }}（综合分 {{ c.score }}）
- 学历：{{ c.education_level }}｜院校：{{ c.school }}｜专业：{{ c.major }}
- 经验：{{ c.years_experience }} 年｜邮箱：{{ c.email }}｜电话：{{ c.phone }}
- 技能：{{ c.skills }}
- 项目：{{ c.project_highlights }}
- 命中明细：{{ c.hit_detail }}
{% if c.deep_line %}- AI 深度解析：{{ c.deep_line }}{% endif %}
{% if c.risks %}- 待验证风险：{{ c.risks }}{% endif %}
{% if c.interview_focus %}- 建议追问：{{ c.interview_focus }}{% endif %}
- 简历文件：{{ c.resume_filename }}

{% endfor %}
{% if review -%}
## 待人工复核（硬性条件存疑，需你确认）

系统按规则判他们「不符合」，但语义判断给出的结论相反，所以没有直接淘汰，
简历放在压缩包的「待复核」目录里。**他们不计入上面的通过人数。**

{% for c in review -%}
- {{ c.name }}（规则分 {{ c.score }}）｜{{ c.dimension }}：{{ c.reason }}
{% endfor -%}

{% endif -%}
{% if rejected -%}
## 未通过筛选（留档，无需处理）

这些简历按当前规则未达到阈值，没有进入面试流程。列在这里是为了让「淘汰」可追溯：
如果认为判断有误（简历里写了等价但不同的说法、或者经历被规则漏掉），
直接告诉 HR 即可把这些候选人捞回来，不需要重新投递。

{% for c in rejected -%}
- {{ c.name }}（{{ c.score }} 分）｜{{ c.reason }}
{% endfor -%}

{% endif -%}
