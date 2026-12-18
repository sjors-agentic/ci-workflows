# Clean twin: ingress from a private range only (ci-workflows self-test).
resource "aws_security_group" "fixture" {
  #checkov:skip=CKV2_AWS_5:the fixture is a lone resource with nothing to attach to
  name        = "ciwf-fixture"
  description = "ci-workflows fixture"

  ingress {
    description = "ssh from the private network"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = ["10.0.0.0/8"]
  }
}
