"""Three-line SDK setup with an offline fake provider; no external calls."""
from metacog_agent import LLMPlanner, LLMPolicy, MetacogKernel, Sandbox
from metacog_agent.backends import PlanResponse

class DemoBackend:
    def generate(self, request):
        return PlanResponse('{"candidates":[{"nodes":[{"id":"list","tool":"list_dir",'
                            '"path":".","depends_on":[]}]}]}')

planner = LLMPlanner(DemoBackend(), policy=LLMPolicy(allow_inference=True))
kernel = MetacogKernel(sandbox=Sandbox(".", allow_write=False), planner=planner)
print(kernel.run("inspect this demo workspace").summary())
