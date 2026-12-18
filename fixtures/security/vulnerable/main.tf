# Deliberately open security group (ci-workflows self-test).
resource "aws_security_group" "fixture" {
  name        = "ciwf-fixture"
  description = "ci-workflows fixture"

  ingress {
    description = "ssh from anywhere"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}
